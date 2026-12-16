"""Targeted unit tests for Greek QC, ASS Lyrics/Signs & Atomic Runner fixes."""

import pysubs2


def test_source_clean_import_requires_aligned_cues_and_autodetects_target_fmt(tmp_path, monkeypatch):
    from utils import source_clean, storage

    proj = "TestShow"
    ep = "S01E01"
    ep_dir = tmp_path / proj / "episodes" / ep
    ep_dir.mkdir(parents=True)

    monkeypatch.setattr(storage, "episode_dir", lambda p, e: ep_dir)
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    saved = {}
    monkeypatch.setattr(storage, "save_episode", lambda p, e, data, meta: saved.update({"data": data, "meta": meta}))

    # Source is ASS, target is SRT with non-overlapping timestamps -> n_aligned == 0 -> translated must be False
    subs = pysubs2.SSAFile()
    subs.events.append(pysubs2.SSAEvent(start=0, end=2000, text="Hello world"))
    raw_ass = subs.to_string("ass")

    target_srt = "1\n00:10:00,000 --> 00:10:02,000\nΓεια σου κόσμε\n"
    res = source_clean.import_and_clean_srt(
        proj,
        ep,
        raw_ass,
        filename="ep1.ass",
        target_srt_content=target_srt,
        extra_metadata={"arr_has_target": True},
    )
    assert res["metadata"]["translated"] is False
    assert res["metadata"]["translation_status"] == "pending"


def test_source_clean_reconstruct_passes_deleted_ass_events_without_unioning_deleted_orig(monkeypatch):
    from utils import source_clean, storage

    subs = pysubs2.SSAFile()
    subs.events.append(pysubs2.SSAEvent(start=0, end=1000, style="Default", text="{\\p1}m 0 0 l 10 10"))
    subs.events.append(pysubs2.SSAEvent(start=1000, end=2000, style="Default", text="Hello"))
    subs.events.append(pysubs2.SSAEvent(start=2000, end=3000, style="Default", text="World"))
    raw_ass = subs.to_string("ass")

    cleaned_data = [
        {"id": "1", "original": "Hello", "translated": "Γεια", "_ass": {"index": 1, "translatable": True}},
        {"id": "2", "original": "World", "translated": "Κόσμε", "_ass": {"index": 2, "translatable": True}},
    ]
    # deleted_orig_indexes=[0] refers to parsed_raw[0] (event 1), NOT event 0 (drawing passthrough).
    # deleted_ass_event_indexes=[0] refers to event 0 (drawing passthrough).
    metadata = {
        "deleted_orig_indexes": [0],
        "deleted_ass_event_indexes": [0],
        "clean_to_orig_map": {"0": [0], "1": [1]},
    }
    captured = {}

    def fake_export_ass(entries, original_content=None, font_scale=1.0, target_lang=None, deleted_event_indices=None, **kwargs):
        captured["deleted_event_indices"] = deleted_event_indices
        return "ok"

    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: metadata)
    monkeypatch.setattr(storage, "load_original_subtitle", lambda p, e: (raw_ass, ".ass"))
    monkeypatch.setattr(source_clean, "export_ass", fake_export_ass)
    out = source_clean.reconstruct_cleaned_srt("TestShow", "S01E01", cleaned_data)
    assert out == "ok"
    assert captured["deleted_event_indices"] == {0}


def test_subtitle_conformance_and_review_pipeline_use_target_lang_code():
    from utils.subtitle_conformance import default_limits, measure, apply_wrapping, flag_violations
    from utils.review_pipeline import select_lines_for_review, apply_review_results, ReviewResult

    rows = [
        {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:03,000",
            "original": "This is a very long English sentence that should be wrapped",
            "translated": "Short primary",
            "translations": {
                "el": "Short primary",
                "fr": "Ceci est une phrase française extrêmement longue qui dépasse largement la limite de caractères",
            },
        }
    ]
    limits = default_limits({"max_chars_per_line": 42, "max_lines": 2, "max_cps": 25})
    res_fr = measure(rows, limits, target_lang_code="fr")
    assert len(res_fr["violations"]) == 1

    changed = apply_wrapping(rows, limits, target_lang_code="fr", primary_code="el")
    assert changed == 1
    assert "\n" in rows[0]["translations"]["fr"]
    assert rows[0]["translated"] == "Short primary"

    flagged = flag_violations(rows, limits, target_lang_code="fr")
    assert flagged >= 0

    selected = select_lines_for_review(rows, {"terms": []}, target_lang_code="fr")
    assert isinstance(selected, list)

    stats = apply_review_results(
        rows,
        [ReviewResult(line_index=0, avg_score=0.4, issues="bad", suggestion="Corrigé", needs_retranslation=True)],
        lang_code="fr",
        primary_code="el",
    )
    assert stats["retranslated"] == 1
    assert rows[0]["translations"]["fr"] == "Corrigé"
    assert rows[0]["translated"] == "Short primary"


def test_atomic_runner_has_no_blanket_tonos_loop():
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "services" / "translation" / "atomic_runner.py"
    text = src.read_text(encoding="utf-8")
    assert "is_japanese_work(project_meta)" in text
    assert text.count("auto_export_translated_subtitle(") == 0


def test_tokenize_and_normalize_strips_ass_escapes_overrides_and_html_markup():
    from utils.text_normalize import GlossaryTermIndex, strip_subtitle_markup, tokenize_and_normalize

    # ASS \N, \n, \h split cleanly without gluing escape letters onto adjacent words
    assert tokenize_and_normalize(r"Καλώς ήρθες στη\NΣυντεχνία.", lang="Greek") == [
        "καλωσ", "ηρθεσ", "στη", "συντεχνια",
    ]
    assert tokenize_and_normalize(r"Welcome to the\NGuild.", lang="English") == [
        "welcome", "to", "the", "guild",
    ]
    assert tokenize_and_normalize(r"One\ntwo\hthree", lang="English") == ["one", "two", "three"]

    # ASS escapes are case-sensitive: \H and \B are NOT ASS escapes and must not drop their letter
    assert tokenize_and_normalize(r"foo\Hbar\Bbaz", lang="English") == ["foo", "hbar", "bbaz"]

    # HTML tags/attributes and ASS override blocks are stripped as word separators
    assert tokenize_and_normalize('<font color="red">Hello</font><i>Guild</i>', lang="English") == [
        "hello", "guild",
    ]
    assert tokenize_and_normalize(r"{\an8\pos(320,240)\fnArial}Συντεχνία", lang="Greek") == [
        "συντεχνια",
    ]
    assert strip_subtitle_markup("") == ""

    # GlossaryTermIndex normalization=False branch also strips markup before substring matching
    index = GlossaryTermIndex(
        [("Guild", "Συντεχνία"), ("red", "κόκκινο")],
        source_lang="English",
        target_lang="Greek",
        normalization=False,
    )
    assert index.match_source(r"Welcome to the\NGuild.") == [0]
    assert index.match_source('<font color="red">Hello</font>') == []
    prepared = index.prepare_target(r"{\an8}Καλώς ήρθες στη\NΣυντεχνία.")
    assert index.target_contains(prepared, 0) is True


def test_glossary_enforcer_and_consistency_report_inherit_clean_ass_tokenization(monkeypatch):
    from utils import consistency, storage
    from utils.glossary_enforcer import detect_glossary_violations, enforce_glossary

    glossary = {
        "terms": [
            {"term": "Guild", "translation": "Συντεχνία"},
            {"term": "red", "translation": "κόκκινο"},
        ]
    }
    monkeypatch.setattr(
        storage,
        "load_global_config",
        lambda: {"morphology_normalization": True, "morphology_stemming": True},
    )

    src_lines = [
        r"Welcome to the\NGuild.",
        r"Welcome to the\NGuild.",
        '<font color="red">Hello there.</font>',
    ]
    trans_lines = [
        r"Καλώς ήρθες στη\NΣυντεχνία.",
        r"Καλώς ήρθες στην\Nομάδα.",
        '<font color="red">Γεια σου.</font>',
    ]

    violations = detect_glossary_violations(src_lines, trans_lines, glossary, target_lang="Greek")
    assert len(violations) == 1
    assert violations[0]["index"] == 1
    assert violations[0]["term"] == "Guild"

    # Valid ASS line is untouched by enforce_glossary
    corrected, count = enforce_glossary(
        [r"Καλώς ήρθες στη\NΣυντεχνία."],
        glossary,
        [r"Welcome to the\NGuild."],
        target_lang="Greek",
    )
    assert count == 0
    assert corrected == [r"Καλώς ήρθες στη\NΣυντεχνία."]

    # consistency.build_report inherits clean tokenization
    monkeypatch.setattr(
        storage,
        "load_project_metadata",
        lambda project_name: {"target_language": "Greek", "glossary": glossary},
    )
    monkeypatch.setattr(storage, "list_episodes", lambda project_name: ["S01E01"])
    monkeypatch.setattr(
        storage,
        "load_episode",
        lambda project_name, ep: {
            "data": [
                {"original": src_lines[0], "translated": trans_lines[0]},
                {"original": src_lines[1], "translated": trans_lines[1]},
                {"original": src_lines[2], "translated": trans_lines[2]},
            ]
        },
    )

    report = consistency.build_report("TestShow")
    assert report["count"] == 1
    assert report["terms"][0]["term"] == "Guild"
    assert report["terms"][0]["occurrences"] == 2
    assert report["terms"][0]["with_canonical"] == 1
    assert report["terms"][0]["drift_count"] == 1
    assert report["terms"][0]["drift"][0]["line_index"] == 1

