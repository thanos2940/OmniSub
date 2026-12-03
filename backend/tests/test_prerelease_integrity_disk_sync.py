"""Disk sync importing a target subtitle whose cue count differs from data.json.

Position means nothing then: rows are matched to file cues by start time, and a
row without a matching cue keeps what it had.
"""

import pytest

from utils import storage
from services.disk_sync_service import DiskSyncService


def _ts(ms):
    h, rem = divmod(ms, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _tc(i, offset_ms=0):
    start = (i + 1) * 3000 + offset_ms
    return f"{_ts(start)} --> {_ts(start + 2000)}"


def _srt(entries):
    return "\n".join(f"{n}\n{tc}\n{text}\n" for n, (tc, text) in enumerate(entries, 1))


@pytest.fixture
def env(tmp_path, monkeypatch):
    projects = tmp_path / "projects"
    projects.mkdir()
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects)
    monkeypatch.setattr("utils.storage_modules.atomic_io.PROJECTS_DIR", projects)
    monkeypatch.setattr("utils.storage_modules.project_store.PROJECTS_DIR", projects)
    monkeypatch.setattr("utils.storage_modules.episode_store.PROJECTS_DIR", projects)
    storage.create_project("DS", {"show_name": "DS", "target_language": "Greek"})
    rows = [{
        "id": str(i + 1),
        "timecode": _tc(i),
        "original": f"Line {i + 1}",
        "translated": "",
        "translations": {"el": f"προηγούμενο {i + 1}"} if i == 3 else {},
    } for i in range(10)]
    storage.save_episode("DS", "S01E01", rows)
    return tmp_path


def _el(i):
    return f"Γραμμή {i + 1}"


def test_missing_cue_aligns_by_timing_and_keeps_the_unmatched_row(env):
    entries = [(_tc(i, offset_ms=120), _el(i)) for i in range(10) if i != 3]  # 9 cues, 4th missing
    sub = env / "S01E01.el.srt"
    sub.write_text(_srt(entries), encoding="utf-8")

    report = {}
    n = DiskSyncService()._import_cues_from_file("DS", "S01E01", sub, "el", report=report)

    rows = storage.load_episode_data("DS", "S01E01")
    assert n == 9
    for i, r in enumerate(rows):
        if i == 3:
            assert r["translations"]["el"] == "προηγούμενο 4"
            assert r["translated"] == ""
        else:
            assert r["translations"]["el"] == _el(i)
    assert report["matched"] == 9 and report["imported"] == 9
    assert report["rows"] == 10 and report["file_cues"] == 9
    assert "differ" in report["reason"]


def test_unrelated_timings_import_nothing(env):
    entries = [(_tc(i, offset_ms=1500), _el(i)) for i in range(7)]
    sub = env / "S01E01.el.srt"
    sub.write_text(_srt(entries), encoding="utf-8")

    report = {}
    n = DiskSyncService()._import_cues_from_file("DS", "S01E01", sub, "el", report=report)

    assert n == 0
    rows = storage.load_episode_data("DS", "S01E01")
    assert rows[3]["translations"]["el"] == "προηγούμενο 4"
    assert all(not r.get("translated") for r in rows)
    assert all(not (r.get("translations") or {}).get("el") for i, r in enumerate(rows) if i != 3)
    assert report["imported"] == 0
    assert "nothing imported" in report["reason"]


def test_equal_counts_import_by_position_as_before(env):
    # Equal counts keep the positional import, timings are not consulted.
    entries = [(_tc(i, offset_ms=5000), _el(i)) for i in range(10)]
    sub = env / "S01E01.el.srt"
    sub.write_text(_srt(entries), encoding="utf-8")

    report = {}
    n = DiskSyncService()._import_cues_from_file("DS", "S01E01", sub, "el", report=report)

    assert n == 10
    rows = storage.load_episode_data("DS", "S01E01")
    assert [r["translations"]["el"] for r in rows] == [_el(i) for i in range(10)]
    assert [r["translated"] for r in rows] == [_el(i) for i in range(10)]
    assert report == {}


def test_each_file_cue_is_used_once():
    from services.disk_sync_service import _align_cues_by_start
    rows = [{"timecode": "00:00:01,000 --> 00:00:02,000"}, {"timecode": "00:00:01,100 --> 00:00:02,000"}]
    cues = [{"timecode": "00:00:01,050 --> 00:00:02,000"}]
    assert _align_cues_by_start(rows, cues) == [(0, 0)]
