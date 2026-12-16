"""Regression tests for deferring project stats recomputation and merging metadata writes.

Verifies:
- ``save_original_subtitle`` returns detected extension, skips metadata write when
  ``write_metadata=False``, and forwards ``update_stats`` when ``write_metadata=True``.
- ``import_and_clean_srt`` writes ``metadata.json`` once, preserves ``original_extension``
  and ``original_format``, indexes the episode immediately, and invokes
  ``update_project_stats_on_change`` at most once (zero times when ``update_stats=False``).
- Bulk series sync (both full and ``episode_filter``), ``sync_project_disk``, and
  ``auto_extract_embedded_subs_for_episodes`` invoke ``update_project_stats_on_change``
  at most once per batch and preserve final project stats and SQLite ``episodes_index`` rows.
"""

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from integrations.media_sync_engine import MediaSyncEngine, SyncResult
from integrations.path_resolver import PathResolver
from integrations.sonarr import SonarrConfig
from services.disk_sync_service import DiskSyncService
from services.embedded_extractor import auto_extract_embedded_subs_for_episodes
from utils import metadata_index, storage
from utils.source_clean import import_and_clean_srt
from utils.storage_modules import episode_store, stats_and_index


SAMPLE_SRT = "1\n00:00:01,000 --> 00:00:02,000\nHello world!\n"
SAMPLE_EL_SRT = "1\n00:00:01,000 --> 00:00:02,000\nΓεια σου κόσμε!\n"
SAMPLE_ASS = """[Script Info]
Title: Test
ScriptType: v4.00+

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello world!
"""


def _count_stats_calls(monkeypatch):
    """Spy on update_project_stats_on_change across both stats_and_index and storage facade."""
    calls = []
    orig = stats_and_index.update_project_stats_on_change

    def spy(project_name: str):
        calls.append(project_name)
        return orig(project_name)

    monkeypatch.setattr(stats_and_index, "update_project_stats_on_change", spy)
    monkeypatch.setattr(storage, "update_project_stats_on_change", spy)
    return calls


def _indexed_episodes(project: str) -> set[str]:
    with metadata_index._conn() as conn:
        rows = conn.execute(
            "SELECT episode FROM episodes_index WHERE project = ?", (project,)
        ).fetchall()
    return {row["episode"] for row in rows}


def _count_metadata_writes(monkeypatch):
    """Count atomic writes to metadata.json inside episode_store."""
    writes = []
    orig_write = episode_store.write_json_atomic

    def spy(path: Path, data):
        if Path(path).name == "metadata.json":
            writes.append(Path(path))
        return orig_write(path, data)

    monkeypatch.setattr(episode_store, "write_json_atomic", spy)
    return writes


def test_save_original_subtitle_flags_and_return_ext(monkeypatch):
    project = "OrigSubFlags"
    storage.create_project(project, {"target_language": "Greek"})
    stats_calls = _count_stats_calls(monkeypatch)
    meta_writes = _count_metadata_writes(monkeypatch)

    # write_metadata=False writes original.ass, cleans stale original.srt, skips metadata.json
    ep_dir = storage.episode_dir(project, "S01E01")
    ep_dir.mkdir(parents=True, exist_ok=True)
    (ep_dir / "original.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    ext = storage.save_original_subtitle(
        project, "S01E01", SAMPLE_ASS, filename="Show.S01E01.en.ass", write_metadata=False
    )
    assert ext == "ass"
    assert (ep_dir / "original.ass").is_file()
    assert not (ep_dir / "original.srt").exists()
    assert not (ep_dir / "metadata.json").exists()
    assert len(meta_writes) == 0
    assert len(stats_calls) == 0

    # write_metadata=True, update_stats=False writes metadata.json without recomputing stats
    ext2 = storage.save_original_subtitle(
        project, "S01E02", SAMPLE_SRT, filename="Show.S01E02.en.srt", update_stats=False, write_metadata=True
    )
    assert ext2 == "srt"
    meta2 = storage.load_episode_metadata(project, "S01E02")
    assert meta2["original_extension"] == "srt"
    assert meta2["original_format"] == "srt"
    assert len(meta_writes) == 1
    assert len(stats_calls) == 0

    # Default behavior writes metadata.json and triggers stats recompute once
    ext3 = storage.save_original_subtitle(
        project, "S01E03", SAMPLE_ASS, filename="Show.S01E03.en.ssa"
    )
    assert ext3 == "ssa"
    meta3 = storage.load_episode_metadata(project, "S01E03")
    assert meta3["original_extension"] == "ssa"
    assert meta3["original_format"] == "ass"
    assert len(meta_writes) == 2
    assert len(stats_calls) == 1


@pytest.mark.parametrize(
    "filename,content,expected_ext,expected_fmt",
    [
        ("Show.S01E01.en.srt", SAMPLE_SRT, "srt", "srt"),
        ("Show.S01E01.en.ass", SAMPLE_ASS, "ass", "ass"),
        ("Show.S01E01.en.ssa", SAMPLE_ASS, "ssa", "ass"),
    ],
)
def test_import_and_clean_srt_single_metadata_write_and_stats_flag(
    monkeypatch, filename, content, expected_ext, expected_fmt
):
    project = f"CleanSingleWrite_{expected_ext}"
    storage.create_project(project, {"target_language": "Greek"})
    stats_calls = _count_stats_calls(monkeypatch)
    meta_writes = _count_metadata_writes(monkeypatch)

    # Default update_stats=True: 1 metadata.json write, 1 stats recompute
    import_and_clean_srt(project, "S01E01", content, filename=filename)
    meta1 = storage.load_episode_metadata(project, "S01E01")
    assert meta1["original_extension"] == expected_ext
    assert meta1["original_format"] == expected_fmt
    assert len(meta_writes) == 1
    assert len(stats_calls) == 1

    # update_stats=False: 1 metadata.json write, 0 additional stats recomputes, immediate SQLite index
    import_and_clean_srt(project, "S01E02", content, filename=filename, update_stats=False)
    meta2 = storage.load_episode_metadata(project, "S01E02")
    assert meta2["original_extension"] == expected_ext
    assert meta2["original_format"] == expected_fmt
    assert len(meta_writes) == 2
    assert len(stats_calls) == 1

    assert _indexed_episodes(project) == {"S01E01", "S01E02"}


@pytest.mark.asyncio
async def test_bulk_series_sync_full_and_filtered_defer_stats(tmp_path, monkeypatch):
    project = "BulkSeriesShow"
    media_dir = tmp_path / "tv" / project / "Season 01"
    media_dir.mkdir(parents=True, exist_ok=True)

    episodes = []
    episode_files = []
    for i in range(1, 7):
        ep_tag = f"S01E{i:02d}"
        video = media_dir / f"{project}.{ep_tag}.mkv"
        video.write_bytes(b"video")
        # Episodes 1..4 have source SRT (+ dual ASS on ep 1), ep 1..2 also have target EL SRT;
        # Episodes 5..6 have no source sub (exercises empty-episode save_episode path)
        if i <= 4:
            (media_dir / f"{project}.{ep_tag}.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")
        if i == 1:
            (media_dir / f"{project}.{ep_tag}.en.ass").write_text(SAMPLE_ASS, encoding="utf-8")
            (media_dir / f"{project}.{ep_tag}.el.ass").write_text(
                SAMPLE_ASS.replace("Hello world!", "Γεια σου κόσμε!"), encoding="utf-8"
            )
        if i <= 2:
            (media_dir / f"{project}.{ep_tag}.el.srt").write_text(SAMPLE_EL_SRT, encoding="utf-8")

        episodes.append({
            "id": 100 + i,
            "seasonNumber": 1,
            "episodeNumber": i,
            "title": f"Ep {i}",
            "hasFile": True,
            "episodeFileId": 200 + i,
        })
        episode_files.append({"id": 200 + i, "path": str(video)})

    engine = MediaSyncEngine(
        sonarr_config=SonarrConfig(base_url="http://sonarr.local", api_key="key", enabled=True),
        resolver=PathResolver([]),
        source_lang_code="en",
        target_lang_code="el",
        scan_ass=True,
    )

    stats_calls = _count_stats_calls(monkeypatch)

    from utils.srt_parser import parse_srt

    with (
        patch("integrations.media_sync_engine.get_episodes", new=AsyncMock(return_value=episodes)),
        patch("integrations.media_sync_engine.get_episode_files", new=AsyncMock(return_value=episode_files)),
    ):
        # 1. Full bulk sync (episode_filter=None): 0 per-episode stats recomputes, final stats persisted directly
        result = SyncResult()
        existing_projects = set()
        await engine._sync_series(
            {"id": 1, "title": project, "path": str(media_dir.parent), "genres": []},
            project,
            result,
            storage,
            parse_srt,
            existing_projects,
            episode_filter=None,
        )
        assert len(stats_calls) == 0
        proj_meta = storage.load_project_metadata(project)
        assert proj_meta["arr_total_episodes"] == 6
        assert proj_meta["arr_translated_episodes"] == 2
        indexed_names = _indexed_episodes(project)
        assert {f"S01E{i:02d}" for i in range(1, 7)}.issubset(indexed_names)

        # 2. Filtered sync (episode_filter={"S01E03", "S01E04"}) when target subs appear:
        # triggers update_project_stats_on_change exactly once at the end.
        (media_dir / f"{project}.S01E03.el.srt").write_text(SAMPLE_EL_SRT, encoding="utf-8")
        (media_dir / f"{project}.S01E04.el.srt").write_text(SAMPLE_EL_SRT, encoding="utf-8")

        result_filtered = SyncResult()
        await engine._sync_series(
            {"id": 1, "title": project, "path": str(media_dir.parent), "genres": []},
            project,
            result_filtered,
            storage,
            parse_srt,
            existing_projects,
            episode_filter={"S01E03", "S01E04"},
        )
        assert len(stats_calls) == 1
        proj_meta_after = storage.load_project_metadata(project)
        assert proj_meta_after["arr_total_episodes"] == 6
        assert proj_meta_after["arr_translated_episodes"] == 4


def test_sync_project_disk_recomputes_stats_once_per_batch(tmp_path, monkeypatch):
    project = "DiskSyncBatchShow"
    media_dir = tmp_path / "media" / project / "Season 01"
    media_dir.mkdir(parents=True, exist_ok=True)
    storage.create_project(project, {
        "show_name": project,
        "target_language": "Greek",
        "path": str(media_dir.parent),
    })

    for i in range(1, 6):
        ep = f"S01E{i:02d}"
        video = media_dir / f"{project} - {ep}.mkv"
        en_sub = media_dir / f"{project} - {ep}.en.srt"
        el_sub = media_dir / f"{project} - {ep}.el.srt"
        video.write_bytes(b"video")
        en_sub.write_text(SAMPLE_SRT, encoding="utf-8")
        if i <= 3:
            el_sub.write_text(SAMPLE_EL_SRT, encoding="utf-8")

        if i <= 2:
            # Episodes 1-2: no data.json yet -> exercises import_and_clean_srt path
            storage.save_episode_metadata(project, ep, {
                "episode_name": ep,
                "arr_media_path": str(video),
                "arr_sub_path": str(en_sub),
                "has_source_sub": True,
                "translated": False,
                "line_count": 0,
            }, update_stats=False)
        else:
            # Episodes 3-5: have untranslated cues; ep 3 has el.srt -> exercises _import_cues_from_file
            storage.save_episode(project, ep, [{
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:02,000",
                "original": "Hello world!",
                "translated": "",
            }], {
                "episode_name": ep,
                "arr_media_path": str(video),
                "arr_sub_path": str(en_sub),
                "has_source_sub": True,
                "translated": False,
                "line_count": 1,
            }, update_stats=False)

    stats_calls = _count_stats_calls(monkeypatch)
    service = DiskSyncService()
    res = service.sync_project_disk(project, import_cues=True)

    assert res["success"] is True
    assert len(stats_calls) == 1
    proj_meta = storage.load_project_metadata(project)
    assert proj_meta["arr_total_episodes"] == 5
    assert proj_meta["arr_translated_episodes"] == 3
    assert len(_indexed_episodes(project)) == 5


@pytest.mark.asyncio
async def test_auto_extract_embedded_subs_recomputes_stats_once_and_in_finally(tmp_path, monkeypatch):
    project = "BatchExtractShow"
    media_dir = tmp_path / "media" / project / "Season 01"
    media_dir.mkdir(parents=True, exist_ok=True)
    storage.create_project(project, {
        "show_name": project,
        "target_language": "Greek",
        "path": str(media_dir.parent),
    })

    for i in range(1, 5):
        ep = f"S01E{i:02d}"
        video = media_dir / f"{project} - {ep}.mkv"
        video.write_bytes(b"video")
        # Episodes 1-2 have external SRT; episodes 3-4 have no external sub (hit extract_embedded_for_episode)
        if i <= 2:
            (media_dir / f"{project} - {ep}.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")
        storage.save_episode(project, ep, [], {
            "episode_name": ep,
            "arr_media_path": str(video),
            "has_source_sub": False,
            "line_count": 0,
        }, update_stats=False)

    stats_calls = _count_stats_calls(monkeypatch)

    seen_update_stats = []

    async def fake_extract(project_name, episode_name, force=False, migrate_srt=True, update_stats=True, **_kwargs):
        seen_update_stats.append(update_stats)
        import_and_clean_srt(
            project_name,
            episode_name,
            SAMPLE_SRT,
            filename=f"{episode_name}.en.srt",
            update_stats=update_stats,
        )
        return {"status": "success", "episode_name": episode_name, "line_count": 1}

    with patch("services.embedded_extractor.extract_embedded_for_episode", side_effect=fake_extract):
        count = await auto_extract_embedded_subs_for_episodes(project)

    assert count == 4
    assert seen_update_stats == [False, False]
    assert len(stats_calls) == 1
    proj_meta = storage.load_project_metadata(project)
    assert proj_meta["arr_total_episodes"] == 4

    # Re-running when nothing needs extraction should do 0 stats recomputes
    stats_calls.clear()
    count2 = await auto_extract_embedded_subs_for_episodes(project)
    assert count2 == 0
    assert len(stats_calls) == 0

    # Interrupting mid-loop after 1 extraction must still update stats once in finally
    for i in range(5, 7):
        ep = f"S01E{i:02d}"
        video = media_dir / f"{project} - {ep}.mkv"
        video.write_bytes(b"video")
        storage.save_episode(project, ep, [], {
            "episode_name": ep,
            "arr_media_path": str(video),
            "has_source_sub": False,
            "line_count": 0,
        }, update_stats=False)

    call_num = 0

    async def failing_on_second(project_name, episode_name, force=False, migrate_srt=True, update_stats=True, **_kwargs):
        nonlocal call_num
        call_num += 1
        if call_num == 1:
            import_and_clean_srt(
                project_name,
                episode_name,
                SAMPLE_SRT,
                filename=f"{episode_name}.en.srt",
                update_stats=update_stats,
            )
            return {"status": "success", "episode_name": episode_name, "line_count": 1}
        raise KeyboardInterrupt("simulated interrupt")

    stats_calls.clear()
    with patch("services.embedded_extractor.extract_embedded_for_episode", side_effect=failing_on_second):
        with pytest.raises(KeyboardInterrupt):
            await auto_extract_embedded_subs_for_episodes(project, episode_names=["S01E05", "S01E06"])

    assert len(stats_calls) == 1
    assert storage.load_project_metadata(project)["arr_total_episodes"] == 6
