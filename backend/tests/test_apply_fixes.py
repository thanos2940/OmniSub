"""Manual 'Apply common fixes' rebuild logic (SubtitleEdit), with the SE CLI mocked.

These cover the part we can test without SubtitleEdit installed: rendering a track to
SRT, re-reading a (re-segmented) output, and re-attaching the counterpart track by
timecode overlap — including the line-count-changing split case.
"""

import pytest
from unittest.mock import patch

from utils import subtitle_fixer
from utils.subtitle_fixer import apply_common_fixes, SubtitleEditUnavailable


def _cue(cid, tc, original, translated=""):
    return {
        "id": cid, "timecode": tc, "original": original,
        "translated": translated,
        "translations": ({"el": translated} if translated else {}),
    }


# Three cues; the middle one is long and the mocked SE splits it into two.
_ROWS = [
    _cue("1", "00:00:01,000 --> 00:00:02,000", "Hello there", "Γεια σου"),
    _cue("2", "00:00:03,000 --> 00:00:06,000", "This is a very long line that gets split", "Μια πολύ μακριά γραμμή"),
    _cue("3", "00:00:07,000 --> 00:00:08,000", "Bye", "Αντίο"),
]

_SPLIT_OUTPUT = (
    "1\n00:00:01,000 --> 00:00:02,000\nHello there\n\n"
    "2\n00:00:03,000 --> 00:00:04,500\nThis is a very long line\n\n"
    "3\n00:00:04,600 --> 00:00:06,000\nthat gets split\n\n"
    "4\n00:00:07,000 --> 00:00:08,000\nBye\n"
)


def test_unconfigured_se_raises():
    with patch.object(subtitle_fixer, "_se_executable", return_value=None):
        with pytest.raises(SubtitleEditUnavailable):
            apply_common_fixes(_ROWS, "source", "el", "el")


def test_source_split_rebuilds_and_flags_new_line():
    with patch.object(subtitle_fixer, "_run_se_cli", return_value=_SPLIT_OUTPUT):
        new_data, stats = apply_common_fixes(_ROWS, "source", "el", "el")

    assert stats == {"before": 3, "after": 4, "changed": True, "track": "source"}
    # Fixed text becomes the source on each cue.
    assert [c["original"] for c in new_data] == [
        "Hello there", "This is a very long line", "that gets split", "Bye",
    ]
    # Untouched cues keep their translation.
    assert new_data[0]["translated"] == "Γεια σου"
    assert new_data[3]["translated"] == "Αντίο"
    # First half of a split carries the old translation; the new half is flagged.
    assert new_data[1]["translated"] == "Μια πολύ μακριά γραμμή"
    assert new_data[2]["translated"] == ""
    assert new_data[2]["needs_review"] is True


def test_target_attaches_source_by_timecode():
    # Same split, but on the translation track: fixed text → translations[el],
    # source re-attached by timecode overlap for editor context.
    with patch.object(subtitle_fixer, "_run_se_cli", return_value=_SPLIT_OUTPUT):
        new_data, stats = apply_common_fixes(_ROWS, "target", "el", "el")

    assert stats["after"] == 4 and stats["track"] == "target"
    # The two split cues both overlap the long middle source cue.
    assert new_data[1]["original"] == "This is a very long line that gets split"
    assert new_data[2]["original"] == "This is a very long line that gets split"
    # Fixed translation text lands on the language track.
    assert new_data[1]["translations"]["el"] == "This is a very long line"
    assert new_data[2]["translations"]["el"] == "that gets split"
    assert new_data[1]["translated"] == "This is a very long line"


def test_no_change_keeps_line_count():
    identity = (
        "1\n00:00:01,000 --> 00:00:02,000\nHello there\n\n"
        "2\n00:00:03,000 --> 00:00:06,000\nThis is a very long line that gets split\n\n"
        "3\n00:00:07,000 --> 00:00:08,000\nBye\n"
    )
    with patch.object(subtitle_fixer, "_run_se_cli", return_value=identity):
        new_data, stats = apply_common_fixes(_ROWS, "source", "el", "el")
    assert stats["changed"] is False
    assert len(new_data) == 3
    assert all(not c.get("needs_review") for c in new_data)
    assert [c["translated"] for c in new_data] == ["Γεια σου", "Μια πολύ μακριά γραμμή", "Αντίο"]


def test_apply_common_fixes_preserves_empty_cues_metadata_and_no_split_duplication():
    """Empty cues and missing-timecode cues are held and reinserted in order;
    non-target translations are not duplicated onto secondary split halves;
    metadata is preserved on unchanged cues; stats['changed'] is True."""
    rows = [
        {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:02,000",
            "original": "Hello there",
            "translated": "Γεια σου",
            "translations": {"el": "Γεια σου", "es": "Hola"},
            "speaker": "Alice",
            "review_issues": "check greeting",
            "is_edited": True,
            "needs_review": True,
            "src_hash": "hash-1",
            "custom_tag": "keep-me",
        },
        {
            "id": "2",
            "timecode": "00:00:02,200 --> 00:00:02,800",
            "original": "",
            "translated": "",
            "translations": {},
            "speaker": "Narrator",
            "review_issues": "placeholder",
            "is_edited": False,
            "needs_review": False,
            "src_hash": "hash-empty",
        },
        {
            "id": "3",
            "timecode": "00:00:03,000 --> 00:00:06,000",
            "original": "This is a very long line that gets split",
            "translated": "Μια πολύ μακριά γραμμή",
            "translations": {"el": "Μια πολύ μακριά γραμμή", "es": "Una linea muy larga que se divide"},
            "speaker": "Bob",
            "review_issues": "long line",
            "is_edited": True,
            "needs_review": False,
            "src_hash": "hash-3",
        },
        {
            "id": "4",
            "timecode": "",
            "original": "Missing timecode note",
            "translated": "",
            "translations": {},
            "custom_tag": "no-tc",
        },
        {
            "id": "5",
            "timecode": "00:00:07,000 --> 00:00:08,000",
            "original": "Bye",
            "translated": "Αντίο",
            "translations": {"el": "Αντίο", "es": "Adios"},
            "speaker": "Alice",
            "is_edited": False,
            "needs_review": False,
            "src_hash": "hash-5",
        },
    ]

    se_output = (
        "1\n00:00:01,000 --> 00:00:02,000\nHola\n\n"
        "2\n00:00:03,000 --> 00:00:04,500\nUna linea muy larga\n\n"
        "3\n00:00:04,600 --> 00:00:06,000\nque se divide\n\n"
        "4\n00:00:07,000 --> 00:00:08,000\nAdios\n"
    )

    with patch.object(subtitle_fixer, "_run_se_cli", return_value=se_output):
        new_data, stats = apply_common_fixes(rows, "target", "es", "el")

    assert stats == {"before": 5, "after": 6, "changed": True, "track": "target"}
    assert [c["id"] for c in new_data] == ["1", "2", "3", "4", "5", "6"]

    # Cue 1 (unchanged): all metadata preserved, both languages intact
    assert new_data[0]["speaker"] == "Alice"
    assert new_data[0]["review_issues"] == "check greeting"
    assert new_data[0]["is_edited"] is True
    assert new_data[0]["needs_review"] is True
    assert new_data[0]["src_hash"] == "hash-1"
    assert new_data[0]["custom_tag"] == "keep-me"
    assert new_data[0]["translated"] == "Γεια σου"
    assert new_data[0]["translations"] == {"el": "Γεια σου", "es": "Hola"}

    # Cue 2 (empty cue): reinserted in position with metadata intact
    assert new_data[1]["timecode"] == "00:00:02,200 --> 00:00:02,800"
    assert new_data[1]["original"] == ""
    assert new_data[1]["speaker"] == "Narrator"
    assert new_data[1]["review_issues"] == "placeholder"
    assert new_data[1]["src_hash"] == "hash-empty"

    # Cue 3 (first split half): keeps primary 'el' and 'translated' synced with primary
    assert new_data[2]["translations"] == {"el": "Μια πολύ μακριά γραμμή", "es": "Una linea muy larga"}
    assert new_data[2]["translated"] == "Μια πολύ μακριά γραμμή"
    assert new_data[2]["speaker"] == "Bob"
    assert new_data[2]["src_hash"] == "hash-3"

    # Cue 4 (second split half): does NOT duplicate 'el', 'translated' cleared, flagged for review
    assert new_data[3]["translations"] == {"es": "que se divide"}
    assert "el" not in new_data[3]["translations"]
    assert new_data[3]["translated"] == ""
    assert new_data[3]["needs_review"] is True
    assert "split" in (new_data[3].get("review_issues") or "").lower()
    assert new_data[3]["speaker"] == "Bob"

    # Cue 5 (missing timecode): reinserted in order
    assert new_data[4]["timecode"] == ""
    assert new_data[4]["original"] == "Missing timecode note"
    assert new_data[4]["custom_tag"] == "no-tc"

    # Cue 6 (last cue): intact
    assert new_data[5]["translations"] == {"el": "Αντίο", "es": "Adios"}
    assert new_data[5]["translated"] == "Αντίο"


def test_apply_common_fixes_reports_changed_when_count_equal_but_structure_or_timecode_differs():
    """Even when len(new_data) == len(parsed_data), a split+drop or timecode change
    must set stats['changed'] = True."""
    # Case 1: 1 cue dropped/merged + 1 cue split -> same length (3 == 3)
    split_and_drop = (
        "1\n00:00:03,000 --> 00:00:04,500\nPart one\n\n"
        "2\n00:00:04,600 --> 00:00:06,000\nPart two\n\n"
        "3\n00:00:07,000 --> 00:00:08,000\nΑντίο\n"
    )
    with patch.object(subtitle_fixer, "_run_se_cli", return_value=split_and_drop):
        new_data, stats = apply_common_fixes(_ROWS, "target", "el", "el")
    assert len(new_data) == len(_ROWS) == 3
    assert stats["changed"] is True

    # Case 2: Same 3 cues, but cue 2's timecode was nudged by SE
    nudged_tc = (
        "1\n00:00:01,000 --> 00:00:02,000\nΓεια σου\n\n"
        "2\n00:00:03,100 --> 00:00:06,200\nΜια πολύ μακριά γραμμή\n\n"
        "3\n00:00:07,000 --> 00:00:08,000\nΑντίο\n"
    )
    with patch.object(subtitle_fixer, "_run_se_cli", return_value=nudged_tc):
        new_data_tc, stats_tc = apply_common_fixes(_ROWS, "target", "el", "el")
    assert len(new_data_tc) == len(_ROWS) == 3
    assert stats_tc["changed"] is True


def test_apply_fixes_and_persist_updates_mapping_when_stats_changed():
    """_apply_fixes_and_persist must update structure_authoritative, clean_to_orig_map,
    and deleted_orig_indexes whenever stats['changed'] is True (even with equal count)."""
    from routers import episodes

    saved = {}
    ep_meta = {
        "original_extension": ".srt",
        "structure_authoritative": False,
        "clean_to_orig_map": {"0": [0], "1": [2], "2": [4]},
        "deleted_orig_indexes": [1, 3],
    }

    nudged_tc = (
        "1\n00:00:01,000 --> 00:00:02,000\nΓεια σου\n\n"
        "2\n00:00:03,100 --> 00:00:06,200\nΜια πολύ μακριά γραμμή\n\n"
        "3\n00:00:07,000 --> 00:00:08,000\nΑντίο\n"
    )

    def fake_save_episode(proj, ep, data, metadata=None):
        saved["data"] = data
        saved["metadata"] = metadata

    with patch("utils.storage.load_episode", return_value={"data": _ROWS}), \
         patch("utils.storage.load_episode_metadata", return_value=dict(ep_meta)), \
         patch("utils.storage.episode_dir", side_effect=lambda p, e: subtitle_fixer.Path("/nonexistent")), \
         patch("utils.storage.save_episode", side_effect=fake_save_episode), \
         patch.object(episodes, "auto_export_translated_subtitle", return_value=None), \
         patch.object(subtitle_fixer, "_run_se_cli", return_value=nudged_tc):
        res = episodes._apply_fixes_and_persist("proj", "E01", "target", "el", "el")

    assert res["stats"]["changed"] is True
    assert saved["metadata"]["structure_authoritative"] is True
    assert saved["metadata"]["clean_to_orig_map"] == {"0": [0], "1": [1], "2": [2]}
    assert saved["metadata"]["deleted_orig_indexes"] == []


def test_fix_subtitles_with_se_exports_target_lang_aligns_splits_and_preserves_metadata():
    """fix_subtitles_with_se(parsed_data, target_lang_code='es') exports Spanish,
    aligns split cues by timecode overlap without shifting subsequent original text,
    keeps Greek primary text intact, and retains all cue metadata."""
    rows = [
        {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:04,000",
            "original": "First long line to split",
            "translated": "Πρώτη μεγάλη γραμμή",
            "translations": {"el": "Πρώτη μεγάλη γραμμή", "es": "Primera linea larga para dividir"},
            "speaker": "Alice",
            "review_issues": "note-1",
            "is_edited": True,
            "needs_review": False,
            "src_hash": "hash-first",
        },
        {
            "id": "2",
            "timecode": "00:00:05,000 --> 00:00:07,000",
            "original": "Second line stays aligned",
            "translated": "Δεύτερη γραμμή",
            "translations": {"el": "Δεύτερη γραμμή", "es": "Segunda linea"},
            "speaker": "Bob",
            "review_issues": "note-2",
            "is_edited": False,
            "needs_review": True,
            "src_hash": "hash-second",
        },
    ]

    captured_srt = {}
    se_split_es = (
        "1\n00:00:01,000 --> 00:00:02,500\nPrimera linea larga\n\n"
        "2\n00:00:02,600 --> 00:00:04,000\npara dividir\n\n"
        "3\n00:00:05,000 --> 00:00:07,000\nSegunda linea.\n"
    )

    def fake_se(srt_in):
        captured_srt["in"] = srt_in
        return se_split_es

    with patch.object(subtitle_fixer, "_se_executable", return_value="/fake/SE"), \
         patch.object(subtitle_fixer, "_run_se_cli", side_effect=fake_se):
        fixed = subtitle_fixer.fix_subtitles_with_se(rows, target_lang_code="es")

    # Exported Spanish text (not Greek) to SE
    assert "Primera linea larga para dividir" in captured_srt["in"]
    assert "Segunda linea" in captured_srt["in"]
    assert "Πρώτη μεγάλη γραμμή" not in captured_srt["in"]

    assert len(fixed) == 3
    # Cue 1 (first split half)
    assert fixed[0]["original"] == "First long line to split"
    assert fixed[0]["translations"]["es"] == "Primera linea larga"
    assert fixed[0]["translations"]["el"] == "Πρώτη μεγάλη γραμμή"
    assert fixed[0]["translated"] == "Πρώτη μεγάλη γραμμή"
    assert fixed[0]["speaker"] == "Alice"
    assert fixed[0]["review_issues"] == "note-1"
    assert fixed[0]["is_edited"] is True
    assert fixed[0]["needs_review"] is False
    assert fixed[0]["src_hash"] == "hash-first"

    # Cue 2 (second split half)
    assert fixed[1]["original"] == "First long line to split"
    assert fixed[1]["translations"] == {"es": "para dividir"}
    assert fixed[1]["translated"] == ""
    assert fixed[1]["needs_review"] is True
    assert fixed[1]["speaker"] == "Alice"

    # Cue 3 (subsequent cue aligned by timecode, NOT shifted!)
    assert fixed[2]["original"] == "Second line stays aligned"
    assert fixed[2]["translations"]["es"] == "Segunda linea."
    assert fixed[2]["translations"]["el"] == "Δεύτερη γραμμή"
    assert fixed[2]["translated"] == "Δεύτερη γραμμή"
    assert fixed[2]["speaker"] == "Bob"
    assert fixed[2]["review_issues"] == "note-2"
    assert fixed[2]["is_edited"] is False
    assert fixed[2]["needs_review"] is True
    assert fixed[2]["src_hash"] == "hash-second"

