"""Tests for extracting embedded target-language (Greek) tracks without AI translation."""

from pathlib import Path
from unittest.mock import MagicMock
import pytest

from services.autopilot import media_inspect


def test_extract_embedded_target_writes_utf8_srt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    video = tmp_path / "JoJo - S06E10.mkv"
    video.write_bytes(b"fake-mkv")

    def fake_run(cmd, capture_output=True, timeout=90, check=False):
        out_path = Path(cmd[-1])
        out_path.write_text("1\n00:00:01,000 --> 00:00:03,000\nΓεια σου κόσμε!\n", encoding="utf-8")
        res = MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setattr("shutil.which", lambda name: "ffmpeg" if name == "ffmpeg" else None)
    monkeypatch.setattr("subprocess.run", fake_run)

    outputs = media_inspect.extract_embedded_target(
        str(video),
        {"stream_index": 18, "codec": "subrip", "is_ass": False},
        target_code="el",
    )
    expected = tmp_path / "JoJo - S06E10.el.srt"
    assert outputs == [str(expected)]
    assert expected.is_file()
    assert "Γεια σου κόσμε!" in expected.read_text(encoding="utf-8-sig")


_HEADER_ONLY_ASS = (
    "[Script Info]\n"
    "ScriptType: v4.00+\n\n"
    "[V4+ Styles]\n"
    "Format: Name, Fontname, Fontsize\n"
    "Style: Default,Arial,20\n\n"
    "[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
)

_COMPLEX_ASS = (
    "[Script Info]\n"
    "ScriptType: v4.00+\n\n"
    "[V4+ Styles]\n"
    "Format: Name, Fontname, Fontsize\n"
    "Style: Default,Arial,20\n"
    "Style: Sign,Arial,24\n"
    "Style: OP-Romaji,Arial,18\n\n"
    "[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,Γεια σου κόσμε!\n"
    "Dialogue: 1,0:00:01.00,0:00:03.00,Default,,0,0,0,,{\\bord2}Γεια σου κόσμε!\n"
    "Dialogue: 0,0:00:04.00,0:00:06.00,Sign,,0,0,0,,{\\pos(320,100)}TOKYO STATION\n"
    "Dialogue: 0,0:00:04.00,0:00:06.00,Default,,0,0,0,,{\\pos(320,100)}TOKYO STATION\n"
    "Dialogue: 0,0:00:07.00,0:00:09.00,OP-Romaji,,0,0,0,,{\\k20}Wa{\\k20}ta{\\k20}shi\n"
    "Dialogue: 0,0:00:07.00,0:00:09.00,Default,,0,0,0,fx,Watashi\n"
    "Dialogue: 0,0:00:10.00,0:00:12.50,Default,,0,0,0,,{\\i1}Καλημέρα{\\i0}\\Nφίλε μου\n"
)

_SIGNS_ONLY_ASS = (
    "[Script Info]\n"
    "ScriptType: v4.00+\n\n"
    "[V4+ Styles]\n"
    "Format: Name, Fontname, Fontsize\n"
    "Style: Sign,Arial,24\n\n"
    "[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    "Dialogue: 0,0:00:04.00,0:00:06.00,Sign,,0,0,0,,{\\pos(320,100)}TOKYO STATION\n"
)


def _make_custom_ffmpeg_dir(tmp_path: Path):
    bin_dir = tmp_path / "custom_ffmpeg"
    bin_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg_bin = bin_dir / "ffmpeg"
    ffprobe_bin = bin_dir / "ffprobe"
    ffmpeg_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    ffprobe_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    return ffmpeg_bin, ffprobe_bin


def test_extract_embedded_target_resolves_custom_ffmpeg_outside_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from integrations.embedded_subs import EmbeddedTools
    from utils import storage

    ffmpeg_bin, ffprobe_bin = _make_custom_ffmpeg_dir(tmp_path)
    monkeypatch.setattr("shutil.which", lambda _name: None)

    seen_cmds = []

    def fake_run(cmd, capture_output=True, timeout=90, check=False):
        seen_cmds.append(cmd)
        Path(cmd[-1]).write_text("1\n00:00:01,000 --> 00:00:03,000\nΓεια σου!\n", encoding="utf-8")
        res = MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setattr("subprocess.run", fake_run)

    # 1. Explicit pre-resolved tools
    v1 = tmp_path / "Show.S01E01.mkv"
    v1.write_bytes(b"fake")
    out1 = media_inspect.extract_embedded_target(
        str(v1),
        {"stream_index": 2, "codec": "subrip", "is_ass": False},
        target_code="el",
        tools=EmbeddedTools(ffmpeg=str(ffmpeg_bin), ffprobe=str(ffprobe_bin)),
    )
    assert out1 == [str(tmp_path / "Show.S01E01.el.srt")]
    assert seen_cmds[-1][0] == str(ffmpeg_bin)

    # 2. Explicit config dict with ffmpeg_path
    v2 = tmp_path / "Show.S01E02.mkv"
    v2.write_bytes(b"fake")
    out2 = media_inspect.extract_embedded_target(
        str(v2),
        {"stream_index": 2, "codec": "subrip", "is_ass": False},
        target_code="el",
        config={"ffmpeg_path": str(ffmpeg_bin)},
    )
    assert out2 == [str(tmp_path / "Show.S01E02.el.srt")]
    assert seen_cmds[-1][0] == str(ffmpeg_bin)

    # 3. Global config fallback when neither tools nor config is passed
    storage.save_global_config({"ffmpeg_path": str(ffmpeg_bin)})
    v3 = tmp_path / "Show.S01E03.mkv"
    v3.write_bytes(b"fake")
    out3 = media_inspect.extract_embedded_target(
        str(v3),
        {"stream_index": 2, "codec": "subrip", "is_ass": False},
        target_code="el",
    )
    assert out3 == [str(tmp_path / "Show.S01E03.el.srt")]
    assert seen_cmds[-1][0] == str(ffmpeg_bin)


def test_extract_embedded_target_repairs_utf8_cp1253_mojibake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from integrations.embedded_subs import EmbeddedTools
    from utils import text_repair

    clean_srt = (
        "1\n00:00:01,000 --> 00:00:03,000\nΓεια σου κόσμε! Καλημέρα σας.\n\n"
        "2\n00:00:04,000 --> 00:00:06,000\nΔεν ξέρω τι να σου πω, φίλε μου.\n"
    )
    mojibake_utf8 = clean_srt.encode("cp1253").decode("cp1252", errors="replace").encode("utf-8")

    video = tmp_path / "Mojibake.S01E01.mkv"
    video.write_bytes(b"fake")

    def fake_run(cmd, capture_output=True, timeout=90, check=False):
        Path(cmd[-1]).write_bytes(mojibake_utf8)
        res = MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setattr("subprocess.run", fake_run)

    outputs = media_inspect.extract_embedded_target(
        str(video),
        {"stream_index": 3, "codec": "subrip", "is_ass": False},
        target_code="el",
        tools=EmbeddedTools(ffmpeg="ffmpeg", ffprobe="ffprobe"),
    )
    expected = tmp_path / "Mojibake.S01E01.el.srt"
    assert outputs == [str(expected)]
    written = expected.read_text(encoding="utf-8-sig")
    assert written == text_repair.decode_subtitle_bytes(mojibake_utf8)
    assert "Γεια σου κόσμε!" in written
    assert "Ãåéá" not in written


@pytest.mark.parametrize(
    "codec,is_ass,payload,ext",
    [
        ("ass", True, _HEADER_ONLY_ASS, ".ass"),
        ("subrip", False, "Not a valid srt\nNo timecodes at all\n", ".srt"),
        ("subrip", False, "", ".srt"),
    ],
)
def test_extract_embedded_target_rejects_unusable_tracks_and_cleans_temps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, codec: str, is_ass: bool, payload: str, ext: str
):
    from integrations.embedded_subs import EmbeddedTools

    video = tmp_path / "EmptyTrack.S01E01.mkv"
    video.write_bytes(b"fake")

    def fake_run(cmd, capture_output=True, timeout=90, check=False):
        Path(cmd[-1]).write_text(payload, encoding="utf-8")
        res = MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setattr("subprocess.run", fake_run)

    status = {}
    outputs = media_inspect.extract_embedded_target(
        str(video),
        {"stream_index": 4, "codec": codec, "is_ass": is_ass},
        target_code="el",
        tools=EmbeddedTools(ffmpeg="ffmpeg", ffprobe="ffprobe"),
        status=status,
    )
    assert outputs == []
    assert status.get("reason") == "unusable"
    assert not (tmp_path / f"EmptyTrack.S01E01.el{ext}").exists()
    assert not (tmp_path / "EmptyTrack.S01E01.el.srt").exists()
    assert list(tmp_path.glob("*.omnisub-tmp-*")) == []


def test_extract_embedded_target_guards_existing_file_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from integrations.embedded_subs import EmbeddedTools

    tools = EmbeddedTools(ffmpeg="ffmpeg", ffprobe="ffprobe")

    # 1. Pre-existing header-only ASS is NOT returned when extraction also yields unusable output
    video_bad = tmp_path / "StaleHeader.S01E01.mkv"
    video_bad.write_bytes(b"fake")
    stale_ass = tmp_path / "StaleHeader.S01E01.el.ass"
    stale_ass.write_text(_HEADER_ONLY_ASS, encoding="utf-8-sig")

    def fake_run_header_only(cmd, capture_output=True, timeout=90, check=False):
        Path(cmd[-1]).write_text(_HEADER_ONLY_ASS, encoding="utf-8")
        res = MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setattr("subprocess.run", fake_run_header_only)
    assert (
        media_inspect.extract_embedded_target(
            str(video_bad),
            {"stream_index": 2, "codec": "ass", "is_ass": True},
            target_code="el",
            tools=tools,
        )
        == []
    )

    # 2. Pre-existing VALID sidecar is preserved without invoking ffmpeg
    video_ok = tmp_path / "AlreadyValid.S01E01.mkv"
    video_ok.write_bytes(b"fake")
    valid_srt = tmp_path / "AlreadyValid.S01E01.el.srt"
    original_content = "1\n00:00:01,000 --> 00:00:03,000\nΥπάρχων υπότιτλος.\n"
    valid_srt.write_text(original_content, encoding="utf-8-sig")

    called = False

    def fail_if_called(*_a, **_k):
        nonlocal called
        called = True
        raise AssertionError("ffmpeg should not run when a valid sidecar already exists")

    monkeypatch.setattr("subprocess.run", fail_if_called)
    outputs = media_inspect.extract_embedded_target(
        str(video_ok),
        {"stream_index": 2, "codec": "subrip", "is_ass": False},
        target_code="el",
        tools=tools,
    )
    assert outputs == [str(valid_srt)]
    assert not called
    assert valid_srt.read_text(encoding="utf-8-sig") == original_content


def test_extract_embedded_target_ass_companion_exports_deduplicated_dialogue_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from integrations.embedded_subs import EmbeddedTools

    video = tmp_path / "Anime.S01E01.mkv"
    video.write_bytes(b"fake")

    def fake_run(cmd, capture_output=True, timeout=90, check=False):
        Path(cmd[-1]).write_text(_COMPLEX_ASS, encoding="utf-8")
        res = MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setattr("subprocess.run", fake_run)

    outputs = media_inspect.extract_embedded_target(
        str(video),
        {"stream_index": 5, "codec": "ass", "is_ass": True},
        target_code="el",
        tools=EmbeddedTools(ffmpeg="ffmpeg", ffprobe="ffprobe"),
    )
    out_ass = tmp_path / "Anime.S01E01.el.ass"
    out_srt = tmp_path / "Anime.S01E01.el.srt"
    assert outputs == [str(out_ass), str(out_srt)]
    assert out_ass.is_file()
    assert out_srt.is_file()

    srt_text = out_srt.read_text(encoding="utf-8-sig")
    assert "TOKYO STATION" not in srt_text
    assert "Watashi" not in srt_text
    assert "{\\" not in srt_text
    assert srt_text.count("Γεια σου κόσμε!") == 1
    assert "Καλημέρα\nφίλε μου" in srt_text
    assert "1\n00:00:01,000 --> 00:00:03,000\nΓεια σου κόσμε!" in srt_text
    assert "2\n00:00:10,000 --> 00:00:12,500\nΚαλημέρα\nφίλε μου" in srt_text
    assert "3\n" not in srt_text


def test_extract_embedded_target_ass_signs_only_keeps_ass_and_skips_empty_srt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from integrations.embedded_subs import EmbeddedTools

    video = tmp_path / "SignsOnly.S01E01.mkv"
    video.write_bytes(b"fake")

    def fake_run(cmd, capture_output=True, timeout=90, check=False):
        Path(cmd[-1]).write_text(_SIGNS_ONLY_ASS, encoding="utf-8")
        res = MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setattr("subprocess.run", fake_run)

    outputs = media_inspect.extract_embedded_target(
        str(video),
        {"stream_index": 5, "codec": "ass", "is_ass": True},
        target_code="el",
        tools=EmbeddedTools(ffmpeg="ffmpeg", ffprobe="ffprobe"),
    )
    out_ass = tmp_path / "SignsOnly.S01E01.el.ass"
    out_srt = tmp_path / "SignsOnly.S01E01.el.srt"
    assert outputs == [str(out_ass)]
    assert out_ass.is_file()
    assert not out_srt.exists()


def test_queue_enqueue_translation_falls_through_on_unusable_embedded_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from integrations import embedded_subs
    from services import queue_service
    from utils import storage
    from utils.translation_queue import TranslationQueue

    ffmpeg_bin, _ = _make_custom_ffmpeg_dir(tmp_path)
    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.setattr(queue_service, "_wake_worker", lambda: None)
    monkeypatch.setattr(queue_service, "_wake_runner", lambda: None)

    video = tmp_path / "Fallthrough.S01E01.mkv"
    video.write_bytes(b"fake")

    storage.save_global_config(
        {
            "ffmpeg_path": str(ffmpeg_bin),
            "autopilot_count_embedded_greek": True,
            "autopilot_extract_embedded_target": True,
        }
    )
    storage.create_project("FallthroughShow", {"show_name": "FallthroughShow", "target_language": "Greek"})
    storage.save_episode_metadata(
        "FallthroughShow",
        "S01E01",
        {"arr_media_path": str(video), "arr_has_target": False},
    )

    greek_ass = embedded_subs.SubtitleTrack(index=4, codec="ass", language="gre", frames=10)
    monkeypatch.setattr(media_inspect, "probe_tracks", lambda _p, _t: [greek_ass])

    seen_cmds = []

    def fake_run(cmd, capture_output=True, timeout=90, check=False):
        seen_cmds.append(cmd)
        Path(cmd[-1]).write_text(_HEADER_ONLY_ASS, encoding="utf-8")
        res = MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setattr("subprocess.run", fake_run)

    with TranslationQueue()._conn() as conn:
        conn.execute("DELETE FROM translation_queue")
        conn.commit()

    item_id = queue_service.enqueue_translation("FallthroughShow", "S01E01")
    assert item_id != ""
    assert seen_cmds and seen_cmds[0][0] == str(ffmpeg_bin)

    ep_meta = storage.load_episode_metadata("FallthroughShow", "S01E01") or {}
    assert not ep_meta.get("arr_has_target")
    assert not (tmp_path / "Fallthrough.S01E01.el.ass").exists()
    assert TranslationQueue().find_item("FallthroughShow", "S01E01") is not None


def test_queue_enqueue_translation_skips_ai_on_valid_embedded_target_with_custom_ffmpeg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from integrations import embedded_subs
    from services import queue_service
    from utils import storage
    from utils.translation_queue import TranslationQueue

    ffmpeg_bin, _ = _make_custom_ffmpeg_dir(tmp_path)
    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.setattr(queue_service, "_wake_worker", lambda: None)
    monkeypatch.setattr(queue_service, "_wake_runner", lambda: None)

    video = tmp_path / "DirectExtract.S01E01.mkv"
    video.write_bytes(b"fake")

    storage.save_global_config(
        {
            "ffmpeg_path": str(ffmpeg_bin),
            "autopilot_count_embedded_greek": True,
            "autopilot_extract_embedded_target": True,
        }
    )
    storage.create_project("DirectShow", {"show_name": "DirectShow", "target_language": "Greek"})
    storage.save_episode_metadata(
        "DirectShow",
        "S01E01",
        {"arr_media_path": str(video), "arr_has_target": False},
    )

    greek_srt = embedded_subs.SubtitleTrack(index=4, codec="subrip", language="ell", frames=100)
    monkeypatch.setattr(media_inspect, "probe_tracks", lambda _p, _t: [greek_srt])

    def fake_run(cmd, capture_output=True, timeout=90, check=False):
        Path(cmd[-1]).write_text("1\n00:00:01,000 --> 00:00:03,000\nΓεια σου!\n", encoding="utf-8")
        res = MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setattr("subprocess.run", fake_run)

    with TranslationQueue()._conn() as conn:
        conn.execute("DELETE FROM translation_queue")
        conn.commit()

    item_id = queue_service.enqueue_translation("DirectShow", "S01E01")
    assert item_id == ""

    ep_meta = storage.load_episode_metadata("DirectShow", "S01E01") or {}
    assert ep_meta.get("arr_has_target") is True
    assert (tmp_path / "DirectExtract.S01E01.el.srt").is_file()
    assert TranslationQueue().find_item("DirectShow", "S01E01") is None


@pytest.mark.asyncio
async def test_autopilot_pipeline_falls_through_when_embedded_target_is_unusable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from datetime import datetime, timedelta, timezone
    from integrations import embedded_subs
    from integrations.media_sync_engine import MediaSyncEngine
    from integrations.path_resolver import PathResolver
    from integrations.sonarr import SonarrConfig
    from services import queue_service
    from services.autopilot.pipeline import AutopilotPipeline
    from services.autopilot.store import AutopilotStore
    from utils import storage
    from utils.translation_queue import TranslationQueue

    ffmpeg_bin, _ = _make_custom_ffmpeg_dir(tmp_path)
    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.setattr("services.autopilot.pipeline.MIN_MEDIA_AGE_SECONDS", 0)
    monkeypatch.setattr(queue_service, "_wake_worker", lambda: None)
    monkeypatch.setattr(queue_service, "_wake_runner", lambda: None)
    monkeypatch.setattr("utils.media_probe_cache.get", lambda *a, **k: None)
    monkeypatch.setattr("utils.media_probe_cache.put", lambda *a, **k: None)

    media_dir = tmp_path / "tv" / "Season 01"
    media_dir.mkdir(parents=True)
    video = media_dir / "Show.S01E01.mkv"
    video.write_bytes(b"\x1aE\xdf\xa3")

    storage.save_global_config(
        {
            "ffmpeg_path": str(ffmpeg_bin),
            "embedded_extraction_enabled": True,
            "default_target_language": "Greek",
            "arr_source_language": "en",
            "autopilot_count_embedded_greek": True,
            "autopilot_extract_embedded_target": True,
        }
    )

    tracks = [
        embedded_subs.SubtitleTrack(index=2, codec="ass", language="gre", frames=10),
        embedded_subs.SubtitleTrack(index=3, codec="ass", language="eng", frames=400),
    ]
    monkeypatch.setattr(embedded_subs, "probe_subtitle_tracks", lambda *_a, **_k: list(tracks))

    seen_cmds = []

    def fake_run(cmd, capture_output=True, timeout=90, check=False):
        seen_cmds.append(cmd)
        Path(cmd[-1]).write_text(_HEADER_ONLY_ASS, encoding="utf-8")
        res = MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setattr("subprocess.run", fake_run)

    with TranslationQueue()._conn() as conn:
        conn.execute("DELETE FROM translation_queue")
        conn.commit()

    store = AutopilotStore(tmp_path / "ap.db")

    def engine_factory():
        return MediaSyncEngine(
            sonarr_config=SonarrConfig(base_url="http://sonarr", api_key="k", enabled=True),
            radarr_config=None,
            resolver=PathResolver(),
            source_lang_code="en",
            target_lang_code="el",
            target_language="Greek",
            embedded_extraction=True,
        )

    pipeline = AutopilotPipeline(
        store,
        engine_factory=engine_factory,
        media_info=lambda _item: {
            "title": "Show",
            "original_language": "English",
            "tags": [],
            "monitored": True,
            "series_type": "standard",
        },
    )
    item, _ = store.upsert_detection(
        source="sonarr",
        kind="episode",
        arr_item_id=101,
        arr_parent_id=7,
        arr_file_id=201,
        media_path=str(video),
        project_name="Show",
        episode_name="S01E01",
        title="Show",
        season=1,
        episode=1,
        detected_at=datetime.now(timezone.utc) - timedelta(minutes=10),
        grace_seconds=300,
    )

    done = await pipeline.process_item(item)
    assert seen_cmds and seen_cmds[0][0] == str(ffmpeg_bin)
    assert done["state"] == "extracting"
    assert done["state"] != "has_greek"
    assert not (media_dir / "Show.S01E01.el.ass").exists()
    assert not (media_dir / "Show.S01E01.el.srt").exists()
