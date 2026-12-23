"""SubtitleEdit fixes are export-only.

SE's SplitLongLines re-segments cues (one long cue -> several). Applying that to the
saved episode would break the editor's required 1:1 mapping with the source — the
cause of the translation/source drift. So SE must run on the EXPORTED FILE only; the
editor data (parsed_srt) must be left untouched.
"""

from unittest.mock import patch

from services import translation_service as ts


def _rows():
    return [
        {"original": "A long line that SE would split into two cues",
         "translated": "Μια πολύ μεγάλη γραμμή",
         "translations": {"el": "Μια πολύ μεγάλη γραμμή"}},
        {"original": "Second", "translated": "Δεύτερη", "translations": {"el": "Δεύτερη"}},
    ]


def test_se_fixes_apply_to_file_but_not_editor_data(tmp_path):
    media = tmp_path / "Show.S01E10.mkv"
    media.write_text("x", encoding="utf-8")
    parsed = _rows()
    metadata = {"arr_media_path": str(media)}

    # SE "splits" the long cue — the file ends up with more cues than the editor.
    fixed = "1\n00:00:01,000 --> 00:00:02,000\nΜια πολύ\nμεγάλη γραμμή\n\n2\n00:00:02,000 --> 00:00:03,000\nΔεύτερη\n"

    with patch("utils.storage.load_project_metadata", return_value={"target_language": "Greek"}), \
         patch("utils.storage.load_global_config", return_value={
             "apply_subtitle_edit_fixes": True,
             "arr_path_mappings": [{"remote": "/media", "local": str(tmp_path)}],
         }), \
         patch("utils.storage.save_episode_metadata"), \
         patch("utils.source_clean.reconstruct_cleaned_srt", return_value="RAW_SRT"), \
         patch("services.translation_service._run_se_cli", return_value=fixed) as se:
        ts.auto_export_translated_subtitle("proj", "S01E10", parsed, metadata)

    # SE was applied to the reconstructed file content with target_lang_code forwarded...
    se.assert_called_once_with("RAW_SRT", target_lang_code="el")
    written = (media.parent / "Show.S01E10.el.srt").read_text(encoding="utf-8-sig")
    assert written == fixed
    # ...but the editor data was NOT re-segmented: still exactly 2 rows, text intact.
    assert len(parsed) == 2
    assert parsed[0]["translations"]["el"] == "Μια πολύ μεγάλη γραμμή"


def test_conformance_wrapping_applies_to_export_copy_only(tmp_path):
    # Conformance is also output-only: wrapping must hit the exported copy, never the
    # editor's translations.
    media = tmp_path / "Show.S01E10.mkv"
    media.write_text("x", encoding="utf-8")
    long_txt = "Μια πάρα πολύ μεγάλη γραμμή που ξεπερνά κατά πολύ το όριο χαρακτήρων ανά σειρά"
    parsed = [{"original": "long", "translated": long_txt, "translations": {"el": long_txt}}]
    metadata = {"arr_media_path": str(media)}

    captured = {}

    def fake_reconstruct(p, e, rows, lang):
        captured["rows"] = rows
        return "RAW"

    cfg = {"conformance_enabled": True, "max_chars_per_line": 30, "max_lines": 2, "max_cps": 17.0}
    with patch("utils.storage.load_project_metadata", return_value={"target_language": "Greek"}), \
         patch("utils.storage.load_global_config", return_value=cfg), \
         patch("utils.storage.save_episode_metadata"), \
         patch("utils.source_clean.reconstruct_cleaned_srt", side_effect=fake_reconstruct):
        ts.auto_export_translated_subtitle("proj", "S01E10", parsed, metadata)

    # Editor data untouched — still one unwrapped line.
    assert parsed[0]["translations"]["el"] == long_txt
    assert "\n" not in parsed[0]["translations"]["el"]
    # The exported copy is a different object and was wrapped onto multiple lines.
    assert captured["rows"] is not parsed
    assert "\n" in captured["rows"][0]["translations"]["el"]


def test_se_skipped_when_disabled(tmp_path):
    media = tmp_path / "Show.S01E10.mkv"
    media.write_text("x", encoding="utf-8")
    parsed = _rows()
    metadata = {"arr_media_path": str(media)}

    with patch("utils.storage.load_project_metadata", return_value={"target_language": "Greek"}), \
         patch("utils.storage.load_global_config", return_value={
             "apply_subtitle_edit_fixes": False,
             "arr_path_mappings": [{"remote": "/media", "local": str(tmp_path)}],
         }), \
         patch("utils.storage.save_episode_metadata"), \
         patch("utils.source_clean.reconstruct_cleaned_srt", return_value="RAW_SRT"), \
         patch("services.translation_service._run_se_cli") as se:
        ts.auto_export_translated_subtitle("proj", "S01E10", parsed, metadata)

    se.assert_not_called()
    written = (media.parent / "Show.S01E10.el.srt").read_text(encoding="utf-8-sig")
    assert written == "RAW_SRT"


def test_structure_authoritative_ass_export_preserves_order_splits_and_does_not_mutate_editor_data():
    """structure_authoritative ASS export handles out-of-order plain splits and indexed splits
    without _ass['split'] while preserving styles/karaoke and leaving editor rows untouched."""
    import copy
    import pysubs2
    from utils import source_clean

    raw_ass = (
        "[Script Info]\nTitle: Auth ASS\nScriptType: v4.00+\nPlayResX: 1920\nPlayResY: 1080\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n"
        "Style: Sign,Arial,40,&H00FFFF00,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,8,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:10:00.00,0:10:04.00,Sign,,0,0,0,,{\\pos(960,80)}LATE SIGN\n"
        "Dialogue: 0,0:00:01.00,0:00:05.00,Default,,0,0,0,,Dialogue line to split\n"
        "Dialogue: 0,0:00:06.00,0:00:08.00,Default,,0,0,0,,{\\k30}la{\\k30}la\n"
    )

    # 1. Plain-row authoritative export with 3 rows (2 split dialogue parts + 1 late sign).
    plain_cleaned = [
        {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:03,000",
            "original": "Dialogue line",
            "translated": "Πρώτο μέρος",
            "translations": {"el": "Πρώτο μέρος"},
        },
        {
            "id": "2",
            "timecode": "00:00:03,000 --> 00:00:05,000",
            "original": "to split",
            "translated": "Δεύτερο μέρος",
            "translations": {"el": "Δεύτερο μέρος"},
        },
        {
            "id": "3",
            "timecode": "00:10:00,000 --> 00:10:04,000",
            "original": "LATE SIGN",
            "translated": "ΑΡΓΗ ΠΙΝΑΚΙΔΑ",
            "translations": {"el": "ΑΡΓΗ ΠΙΝΑΚΙΔΑ"},
        },
    ]
    plain_snapshot = copy.deepcopy(plain_cleaned)

    with patch("utils.storage.load_episode_metadata", return_value={"structure_authoritative": True}), \
         patch("utils.storage.load_original_subtitle", return_value=(raw_ass, ".ass")), \
         patch("utils.storage.load_global_config", return_value={"autobalance_export_lines": False}):
        out_plain = source_clean.reconstruct_cleaned_srt("proj", "E01", plain_cleaned, "el")

    assert plain_cleaned == plain_snapshot
    subs_plain = pysubs2.SSAFile.from_string(out_plain)
    defaults = sorted(
        [(ev.start, ev.end, ev.text) for ev in subs_plain.events if ev.style == "Default" and "\\k" not in ev.text],
        key=lambda x: x[0],
    )
    assert defaults == [(1000, 3000, "Πρώτο μέρος"), (3000, 5000, "Δεύτερο μέρος")]
    assert any(ev.style == "Sign" and ev.start == 600_000 and "ΑΡΓΗ ΠΙΝΑΚΙΔΑ" in ev.text for ev in subs_plain.events)
    assert any("{\\k30}la{\\k30}la" in ev.text for ev in subs_plain.events)

    # 2. Indexed authoritative export sharing _ass["index"] without _ass["split"].
    indexed_cleaned = [
        {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:02,500",
            "original": "Dialogue line",
            "translated": "Μέρος Α",
            "translations": {"el": "Μέρος Α"},
            "_ass": {"index": 1, "kind": "dialogue", "translatable": True, "start_ms": 1000, "end_ms": 5000},
        },
        {
            "id": "2",
            "timecode": "00:00:02,500 --> 00:00:05,000",
            "original": "to split",
            "translated": "Μέρος Β",
            "translations": {"el": "Μέρος Β"},
            "_ass": {"index": 1, "kind": "dialogue", "translatable": True, "start_ms": 1000, "end_ms": 5000},
        },
        {
            "id": "3",
            "timecode": "00:10:00,000 --> 00:10:04,000",
            "original": "LATE SIGN",
            "translated": "ΑΡΓΗ ΠΙΝΑΚΙΔΑ",
            "translations": {"el": "ΑΡΓΗ ΠΙΝΑΚΙΔΑ"},
            "_ass": {
                "index": 0,
                "kind": "sign",
                "translatable": True,
                "prefix_tags": "{\\pos(960,80)}",
                "suffix_tags": "",
                "start_ms": 600_000,
                "end_ms": 604_000,
            },
        },
    ]
    indexed_snapshot = copy.deepcopy(indexed_cleaned)

    with patch("utils.storage.load_episode_metadata", return_value={"structure_authoritative": True}), \
         patch("utils.storage.load_original_subtitle", return_value=(raw_ass, ".ass")), \
         patch("utils.storage.load_global_config", return_value={"autobalance_export_lines": False}):
        out_indexed = source_clean.reconstruct_cleaned_srt("proj", "E01", indexed_cleaned, "el")

    assert indexed_cleaned == indexed_snapshot
    subs_indexed = pysubs2.SSAFile.from_string(out_indexed)
    indexed_defaults = sorted(
        [(ev.start, ev.end, ev.text) for ev in subs_indexed.events if ev.style == "Default" and "\\k" not in ev.text],
        key=lambda x: x[0],
    )
    assert indexed_defaults == [(1000, 2500, "Μέρος Α"), (2500, 5000, "Μέρος Β")]
    assert indexed_defaults[0][1] <= indexed_defaults[1][0]


def test_prepare_srt_content_runs_se_after_reconstruct_for_secondary_language():
    """Browser download must reconstruct the requested secondary language first, then
    run _run_se_cli on that SRT string without mutating saved editor data."""
    import copy
    from routers import episodes

    lines = [
        {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:03,000",
            "original": "Hello world",
            "translated": "Γεια σου κόσμε",
            "translations": {"el": "Γεια σου κόσμε", "es": "Hola mundo"},
            "speaker": "Alice",
            "review_issues": "check tone",
            "is_edited": True,
            "needs_review": True,
            "src_hash": "abc123",
        }
    ]
    snapshot = copy.deepcopy(lines)
    ep_data = {"data": lines}
    reconstructed_es = "1\n00:00:01,000 --> 00:00:03,000\nHola mundo\n"
    fixed_es = "1\n00:00:01,000 --> 00:00:03,000\n¡Hola mundo!\n"
    call_order = []

    def fake_reconstruct(proj, ep, rows, lang):
        call_order.append(("reconstruct", lang))
        assert rows is lines
        return reconstructed_es

    def fake_se(srt):
        call_order.append(("se", srt))
        return fixed_es

    with patch("utils.storage.load_episode_metadata", return_value={"original_extension": ".srt"}), \
         patch("utils.source_clean.reconstruct_cleaned_srt", side_effect=fake_reconstruct), \
         patch.object(episodes, "_run_se_cli", side_effect=fake_se):
        out = episodes._prepare_srt_content(
            "proj", "E01", ep_data, {"apply_subtitle_edit_fixes": True}, "es"
        )

    assert out == fixed_es
    assert call_order == [("reconstruct", "es"), ("se", reconstructed_es)]
    assert lines == snapshot


def test_prepare_srt_content_skips_se_for_ass_and_ssa():
    """ASS/SSA episodes must never be passed through _run_se_cli."""
    from routers import episodes

    ep_data = {"data": [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": "Hola"}]}
    for ext in (".ass", "ASS", ".ssa", "ssa"):
        with patch("utils.storage.load_episode_metadata", return_value={"original_extension": ext}), \
             patch("utils.source_clean.reconstruct_cleaned_srt", return_value="RAW_ASS"), \
             patch.object(episodes, "_run_se_cli") as mock_se:
            out = episodes._prepare_srt_content(
                "proj", "E01", ep_data, {"apply_subtitle_edit_fixes": True}, "es"
            )
        assert out == "RAW_ASS"
        mock_se.assert_not_called()


def test_auto_export_forwards_target_lang_to_se_and_preserves_japanese_wrapping(tmp_path):
    """auto_export_translated_subtitle forwards tgt_lang to _run_se_cli so Japanese
    wrapping stays within 16 CPL without inserted spaces, while staying compatible
    with single-argument monkeypatched SE callables."""
    from utils import subtitle_fixer as sf
    from utils.srt_parser import parse_srt

    media = tmp_path / "Show.S01E10.mkv"
    media.write_text("x", encoding="utf-8")
    ja_36 = "これはすでに適切に改行された日本語の字幕であり、長い文章になっています。"
    assert len(ja_36) == 36
    parsed = [{
        "id": "1",
        "timecode": "00:00:01,000 --> 00:00:05,000",
        "original": "A long Japanese subtitle line.",
        "translated": ja_36,
        "translations": {"ja": ja_36},
    }]
    metadata = {"arr_media_path": str(media)}
    captured = {}

    def fake_se(srt_content, target_lang_code=None):
        captured["lang"] = target_lang_code
        return sf._balance_srt(srt_content, target_lang_code=target_lang_code)

    wrapped_srt = "1\n00:00:01,000 --> 00:00:05,000\nこれはすでに適切に改行さ\nれた日本語の字幕であり、\n長い文章になっています。\n"
    cfg = {
        "apply_subtitle_edit_fixes": True,
        "conformance_enabled": True,
        "arr_path_mappings": [{"remote": "/media", "local": str(tmp_path)}],
    }

    with patch("utils.storage.load_project_metadata", return_value={"target_language": "Japanese"}), \
         patch("utils.storage.load_global_config", return_value=cfg), \
         patch("utils.subtitle_fixer.load_global_config", return_value={}), \
         patch("utils.storage.save_episode_metadata"), \
         patch("utils.source_clean.reconstruct_cleaned_srt", return_value=wrapped_srt), \
         patch("services.translation_service._run_se_cli", side_effect=fake_se):
        ts.auto_export_translated_subtitle("proj", "S01E10", parsed, metadata, force=True)

    assert captured["lang"] == "ja"
    written = (media.parent / "Show.S01E10.ja.srt").read_text(encoding="utf-8-sig")
    cues = parse_srt(written)
    assert len(cues) == 1
    text = cues[0]["original"]
    assert "\n" in text
    assert " " not in text
    assert all(len(line) <= 16 for line in text.split("\n"))
    assert "".join(text.split("\n")) == ja_36

    # Single-argument monkeypatched callable still works without TypeError.
    legacy_calls = []

    def legacy_one_arg_se(srt_content):
        legacy_calls.append(srt_content)
        return srt_content

    with patch("utils.storage.load_project_metadata", return_value={"target_language": "Japanese"}), \
         patch("utils.storage.load_global_config", return_value=cfg), \
         patch("utils.storage.save_episode_metadata"), \
         patch("utils.source_clean.reconstruct_cleaned_srt", return_value=wrapped_srt), \
         patch("services.translation_service._run_se_cli", new=legacy_one_arg_se):
        ts.auto_export_translated_subtitle("proj", "S01E10", parsed, metadata, force=True)

    assert legacy_calls == [wrapped_srt]


def test_prepare_srt_content_forwards_target_lang_to_se():
    from routers import episodes

    ep_data = {"data": [{"id": "1", "timecode": "00:00:01,000 --> 00:00:03,000", "original": "Hi", "translated": "こんにちは"}]}
    with patch("utils.storage.load_episode_metadata", return_value={"original_extension": ".srt"}), \
         patch("utils.source_clean.reconstruct_cleaned_srt", return_value="RAW_JA"), \
         patch.object(episodes, "_run_se_cli", return_value="FIXED_JA") as mock_se:
        out = episodes._prepare_srt_content(
            "proj", "E01", ep_data, {"apply_subtitle_edit_fixes": True}, "ja"
        )

    assert out == "FIXED_JA"
    mock_se.assert_called_once_with("RAW_JA", target_lang_code="ja")



