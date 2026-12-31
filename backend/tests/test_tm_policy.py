"""Unit tests for the shared Translation Memory lane policy (services/tm_policy.py)."""

from services.tm_policy import (
    filter_writeback_pairs,
    is_tm_enabled,
    prefill_exact_matches,
    writeback_filtered_translations,
)


def test_is_tm_enabled_honors_global_and_disable_flag():
    assert is_tm_enabled({"tm_enabled": True}, disable_tm=False) is True
    assert is_tm_enabled({}, disable_tm=False) is True
    assert is_tm_enabled({"tm_enabled": False}, disable_tm=False) is False
    assert is_tm_enabled({"tm_enabled": True}, disable_tm=True) is False


def test_prefill_exact_matches_honors_config_keys_and_skips_protected_cues(monkeypatch):
    import utils.translation_memory as tm_mod

    captured = {}

    class FakeTM:
        def __init__(self, project, lang_code=None):
            captured["init"] = (project, lang_code)

        def get_exact_matches(
            self,
            source_lines,
            threshold=0.95,
            max_words=None,
            require_same_speaker=False,
            speakers=None,
        ):
            captured["kwargs"] = {
                "source_lines": source_lines,
                "threshold": threshold,
                "max_words": max_words,
                "require_same_speaker": require_same_speaker,
                "speakers": speakers,
            }
            return {
                0: {"target": "Γεια σου"},
                1: {"target": "Καλώς ήρθες"},
            }

    monkeypatch.setattr(tm_mod, "TranslationMemory", FakeTM)

    cues = [
        {"original": "Hello there", "character": "Alice"},
        {"original": "{\\k10}Song", "_ass": {"translatable": False, "name": "OP"}},
        {"original": "Already done", "translated": "Ήδη έτοιμο", "translations": {"el": "Ήδη έτοιμο"}},
        {"original": "Checkpointed", "character": "Bob"},
        {"original": "Welcome", "_ass": {"name": "Eren", "translatable": True}},
    ]
    cfg = {
        "tm_enabled": True,
        "tm_exact_match_threshold": 0.98,
        "tm_exact_reuse_max_words": 6,
        "tm_exact_reuse_require_same_speaker": True,
    }

    res = prefill_exact_matches(
        cues,
        project_name="ShowX",
        target_code="el",
        is_primary=True,
        config=cfg,
        skip_indices={3},
    )

    assert res.enabled is True
    assert res.error is None
    assert res.count == 2
    assert res.prefilled_indices == [0, 4]
    assert captured["init"] == ("ShowX", "el")
    assert captured["kwargs"]["source_lines"] == ["Hello there", "Welcome"]
    assert captured["kwargs"]["threshold"] == 0.98
    assert captured["kwargs"]["max_words"] == 6
    assert captured["kwargs"]["require_same_speaker"] is True
    assert captured["kwargs"]["speakers"] == ["Alice", "Eren"]

    assert cues[0]["translated"] == "Γεια σου"
    assert cues[0]["translations"]["el"] == "Γεια σου"
    assert cues[0]["from_tm"] is True

    assert not cues[1].get("from_tm")
    assert cues[2]["translated"] == "Ήδη έτοιμο"
    assert not cues[2].get("from_tm")
    assert not cues[3].get("from_tm")

    assert cues[4]["translated"] == "Καλώς ήρθες"
    assert cues[4]["translations"]["el"] == "Καλώς ήρθες"
    assert cues[4]["from_tm"] is True


def test_prefill_exact_matches_disabled_never_instantiates_tm(monkeypatch):
    import utils.translation_memory as tm_mod

    class FailTM:
        def __init__(self, *a, **kw):
            raise AssertionError("TranslationMemory must not be instantiated when disabled")

    monkeypatch.setattr(tm_mod, "TranslationMemory", FailTM)

    cues = [{"original": "Hello"}]
    r1 = prefill_exact_matches(cues, project_name="ShowX", target_code="el", config={"tm_enabled": False})
    r2 = prefill_exact_matches(cues, project_name="ShowX", target_code="el", config={"tm_enabled": True}, disable_tm=True)
    assert r1.enabled is False and r1.count == 0 and r1.tm is None
    assert r2.enabled is False and r2.count == 0 and r2.tm is None


def test_prefill_exact_matches_is_non_fatal_on_error(monkeypatch):
    import utils.translation_memory as tm_mod

    class BrokenTM:
        def __init__(self, project, lang_code=None):
            pass

        def get_exact_matches(self, *a, **kw):
            raise RuntimeError("LanceDB unavailable")

    monkeypatch.setattr(tm_mod, "TranslationMemory", BrokenTM)

    cues = [{"original": "Hello"}]
    res = prefill_exact_matches(cues, project_name="ShowX", target_code="el", config={"tm_enabled": True})
    assert res.enabled is True
    assert res.count == 0
    assert res.error and "LanceDB unavailable" in res.error


def test_filter_writeback_pairs_enforces_duplicate_or_short_and_exclusions(monkeypatch):
    from utils import storage

    monkeypatch.setattr(
        storage,
        "get_project_line_frequencies",
        lambda project: {
            "previously on our favorite show": 2,
            "this is a long unique dialogue sentence": 1,
        },
    )

    cues = [
        # Short (<= 3 words) -> INCLUDE
        {"original": "Yes, sir.", "translated": "Μάλιστα, κύριε.", "translations": {"el": "Μάλιστα, κύριε."}},
        # Recurring (>= 2 in project) -> INCLUDE
        {"original": "Previously on our favorite show", "translated": "Προηγουμένως στη σειρά", "translations": {"el": "Προηγουμένως στη σειρά"}},
        # Long unique (> 3 words, count == 1) -> EXCLUDE
        {"original": "This is a long unique dialogue sentence", "translated": "Μοναδική μεγάλη πρόταση", "translations": {"el": "Μοναδική μεγάλη πρόταση"}},
        # Pre-filled from TM -> EXCLUDE
        {"original": "Hold on.", "translated": "Περίμενε.", "translations": {"el": "Περίμενε."}, "from_tm": True},
        # ASS passthrough -> EXCLUDE
        {"original": "La", "translated": "Λα", "translations": {"el": "Λα"}, "_ass": {"translatable": False}},
        # Flagged needs_review -> EXCLUDE
        {"original": "Wait!", "translated": "Περίμενε!", "translations": {"el": "Περίμενε!"}, "needs_review": True},
        # Untranslated (empty) -> EXCLUDE
        {"original": "Stop!", "translated": "", "translations": {}},
        # Untranslated (still English for Greek target) -> EXCLUDE
        {"original": "No way!", "translated": "No way!", "translations": {"el": "No way!"}},
    ]

    sources, targets = filter_writeback_pairs(cues, project_name="ShowX", target_code="el", is_primary=True)
    assert sources == ["Yes, sir.", "Previously on our favorite show"]
    assert targets == ["Μάλιστα, κύριε.", "Προηγουμένως στη σειρά"]


def test_writeback_filtered_translations_respects_disable_and_handles_errors(monkeypatch):
    from utils import storage
    import utils.translation_memory as tm_mod

    monkeypatch.setattr(storage, "get_project_line_frequencies", lambda project: {})

    class FailIfCalledTM:
        def __init__(self, *a, **kw):
            raise AssertionError("Should not instantiate TM when disabled")

    monkeypatch.setattr(tm_mod, "TranslationMemory", FailIfCalledTM)
    cues = [{"original": "Yes.", "translated": "Ναι.", "translations": {"el": "Ναι."}}]

    r1 = writeback_filtered_translations(
        cues, project_name="ShowX", episode_name="E01", target_code="el", config={"tm_enabled": False}
    )
    r2 = writeback_filtered_translations(
        cues, project_name="ShowX", episode_name="E01", target_code="el", config={"tm_enabled": True}, disable_tm=True
    )
    assert r1.enabled is False and r1.stored_count == 0
    assert r2.enabled is False and r2.stored_count == 0

    class BrokenTM:
        def __init__(self, project, lang_code=None):
            pass

        def add_translations(self, *a, **kw):
            raise RuntimeError("embedder crash")

    monkeypatch.setattr(tm_mod, "TranslationMemory", BrokenTM)
    r3 = writeback_filtered_translations(
        cues, project_name="ShowX", episode_name="E01", target_code="el", config={"tm_enabled": True}
    )
    assert r3.enabled is True
    assert r3.stored_count == 0
    assert r3.error and "embedder crash" in r3.error


def test_prefill_exact_matches_transfers_outer_wrappers_and_skips_midline_differences():
    class StubTM:
        def get_exact_matches(self, source_lines, **kwargs):
            return {
                0: {"source": "Yeah.", "target": "Ναι."},
                1: {"source": "<i>Yeah.</i>", "target": "<i>Ναι.</i>"},
                2: {"source": "Yeah.", "target": "Ναι."},
                3: {"source": "{\\an8}Yeah.", "target": "{\\an8}Ναι."},
                4: {"source": "<i>Yeah.</i>", "target": "<i>Ναι.</i>"},
                5: {"source": "Yeah.", "target": "Ναι."},
                6: {"source": "I really mean it.", "target": "Το εννοώ πραγματικά."},
                7: {"source": "I <i>really</i> mean it.", "target": "Το εννοώ <i>πραγματικά</i>."},
                8: {"source": "A and B.", "target": "Α και Β."},
                9: {"source": "Hello world.", "target": "Γεια κόσμε."},
                10: {"source": "I <i>really</i> mean it.", "target": "Το εννοώ <i>πραγματικά</i>."},
                11: {"source": "Hello\\Nworld.", "target": "Γεια\\Nκόσμε."},
            }

    cues = [
        {"original": "<i>Yeah.</i>"},
        {"original": "Yeah."},
        {"original": "{\\an8}Yeah."},
        {"original": "Yeah."},
        {"original": '<font color="#FFFF00">Yeah.</font>'},
        {"original": "{\\an8}<i>Yeah.</i>"},
        {"original": "I <i>really</i> mean it."},
        {"original": "I really mean it."},
        {"original": "<i>A</i> and <i>B</i>."},
        {"original": "Hello\\Nworld."},
        {"original": "I <i>really</i> mean it!"},
        {"original": "<i>Hello\\Nworld.</i>"},
    ]

    res = prefill_exact_matches(
        cues,
        project_name="MarkupShow",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True},
        tm=StubTM(),
    )
    assert res.error is None
    assert res.prefilled_indices == [0, 1, 2, 3, 4, 5, 10, 11]

    # Outer wrappers transferred / stripped cleanly
    assert cues[0]["translated"] == "<i>Ναι.</i>"
    assert cues[1]["translated"] == "Ναι."
    assert cues[2]["translated"] == "{\\an8}Ναι."
    assert cues[3]["translated"] == "Ναι."
    assert cues[4]["translated"] == '<font color="#FFFF00">Ναι.</font>'
    assert cues[5]["translated"] == "{\\an8}<i>Ναι.</i>"

    # Differing mid-line inline markup and \N escapes skipped for LLM fallback
    for skipped_idx in (6, 7, 8, 9):
        assert not cues[skipped_idx].get("from_tm")
        assert not cues[skipped_idx].get("translated")

    # Identical mid-line markup reused; identical \N with added outer <i> transferred
    assert cues[10]["translated"] == "Το εννοώ <i>πραγματικά</i>."
    assert cues[11]["translated"] == "<i>Γεια\\Nκόσμε.</i>"


def test_filter_writeback_pairs_counts_visible_words_and_merges_tagged_frequencies(monkeypatch):
    from utils import storage

    monkeypatch.setattr(
        storage,
        "get_project_line_frequencies",
        lambda project: {
            "Previously on our favorite show.": 1,
            "<i>Previously on our favorite show.</i>": 1,
        },
    )

    cues = [
        # 2 visible words with attribute-heavy tag (4 raw whitespace tokens) -> INCLUDE
        {
            "original": '<font color="#FFFF00" size="24">Yes, sir.</font>',
            "translated": '<font color="#FFFF00" size="24">Μάλιστα, κύριε.</font>',
            "translations": {"el": '<font color="#FFFF00" size="24">Μάλιστα, κύριε.</font>'},
        },
        # Plain + italicized frequencies merge to 2 -> INCLUDE
        {
            "original": "<i>Previously on our favorite show.</i>",
            "translated": "<i>Προηγουμένως στη σειρά.</i>",
            "translations": {"el": "<i>Προηγουμένως στη σειρά.</i>"},
        },
        # Markup-only cue (0 visible words) -> EXCLUDE
        {
            "original": "<i></i>",
            "translated": "<i></i>",
            "translations": {"el": "<i></i>"},
        },
    ]

    sources, targets = filter_writeback_pairs(
        cues, project_name="TagFreqShow", target_code="el", is_primary=True
    )
    assert sources == [
        '<font color="#FFFF00" size="24">Yes, sir.</font>',
        "<i>Previously on our favorite show.</i>",
    ]
    assert len(targets) == 2


def test_adapt_tm_target_markup_peels_paired_trailing_ass_tags_bidirectionally():
    from services.tm_policy import _adapt_tm_target_markup

    # Plain -> ASS paired closing/reset tags
    assert _adapt_tm_target_markup("{\\i1}I'm sorry.{\\i0}", "I'm sorry.", "Συγγνώμη.") == "{\\i1}Συγγνώμη.{\\i0}"
    assert _adapt_tm_target_markup("{\\b1}Wait!{\\b0}", "Wait!", "Περίμενε!") == "{\\b1}Περίμενε!{\\b0}"
    assert _adapt_tm_target_markup("{\\u1}Title{\\u0}", "Title", "Τίτλος") == "{\\u1}Τίτλος{\\u0}"
    assert _adapt_tm_target_markup("{\\s1}Old{\\s0}", "Old", "Παλιό") == "{\\s1}Παλιό{\\s0}"
    assert _adapt_tm_target_markup("{\\i1}I'm sorry.{\\r}", "I'm sorry.", "Συγγνώμη.") == "{\\i1}Συγγνώμη.{\\r}"
    assert (
        _adapt_tm_target_markup("{\\i1}I'm sorry.{\\rDefault}", "I'm sorry.", "Συγγνώμη.")
        == "{\\i1}Συγγνώμη.{\\rDefault}"
    )

    # ASS paired closing/reset tags -> Plain
    assert _adapt_tm_target_markup("I'm sorry.", "{\\i1}I'm sorry.{\\i0}", "{\\i1}Συγγνώμη.{\\i0}") == "Συγγνώμη."
    assert _adapt_tm_target_markup("Wait!", "{\\b1}Wait!{\\b0}", "{\\b1}Περίμενε!{\\b0}") == "Περίμενε!"
    assert _adapt_tm_target_markup("I'm sorry.", "{\\i1}I'm sorry.{\\r}", "{\\i1}Συγγνώμη.{\\r}") == "Συγγνώμη."

    # Cross-format ASS <-> HTML
    assert (
        _adapt_tm_target_markup("{\\i1}I'm sorry.{\\i0}", "<i>I'm sorry.</i>", "<i>Συγγνώμη.</i>")
        == "{\\i1}Συγγνώμη.{\\i0}"
    )
    assert (
        _adapt_tm_target_markup("<i>I'm sorry.</i>", "{\\i1}I'm sorry.{\\i0}", "{\\i1}Συγγνώμη.{\\i0}")
        == "<i>Συγγνώμη.</i>"
    )

    # Nested ASS + HTML wrappers in both orders
    assert (
        _adapt_tm_target_markup("<i>{\\i1}Hello{\\i0}</i>", "Hello", "Γεια")
        == "<i>{\\i1}Γεια{\\i0}</i>"
    )
    assert (
        _adapt_tm_target_markup("{\\i1}<i>Hello</i>{\\i0}", "Hello", "Γεια")
        == "{\\i1}<i>Γεια</i>{\\i0}"
    )
    assert (
        _adapt_tm_target_markup("Hello", "<i>{\\i1}Hello{\\i0}</i>", "<i>{\\i1}Γεια{\\i0}</i>")
        == "Γεια"
    )
    assert (
        _adapt_tm_target_markup("Hello", "{\\i1}<i>Hello</i>{\\i0}", "{\\i1}<i>Γεια</i>{\\i0}")
        == "Γεια"
    )

    # Mid-line ASS spans must NOT be treated as whole-line wrappers against plain TM entries
    assert _adapt_tm_target_markup("{\\i1}A{\\i0} and {\\i1}B{\\i0}", "A and B", "Α και Β") is None
    assert _adapt_tm_target_markup("A and B", "{\\i1}A{\\i0} and {\\i1}B{\\i0}", "{\\i1}Α{\\i0} και {\\i1}Β{\\i0}") is None

    # Stray trailing closing tag without a leading ASS block must NOT be peeled or transferred
    assert _adapt_tm_target_markup("Hello{\\i0}", "Hello", "Γεια") is None
    assert _adapt_tm_target_markup("Hello", "Hello{\\i0}", "Γεια{\\i0}") is None
    assert _adapt_tm_target_markup("<i>Hello{\\i0}</i>", "Hello", "Γεια") is None


def test_prefill_exact_matches_skips_lookup_when_no_cues_are_eligible():
    called = []

    class ShouldNotQueryTM:
        def get_exact_matches(self, *args, **kwargs):
            called.append((args, kwargs))
            return {}

    cues = [
        {"original": "   "},
        {"original": "{\\k10}Song", "_ass": {"translatable": False}},
        {"original": "Already done", "translated": "Έτοιμο", "translations": {"el": "Έτοιμο"}},
        {"original": "Skipped cue"},
    ]

    res = prefill_exact_matches(
        cues,
        project_name="ShowX",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True},
        tm=ShouldNotQueryTM(),
        skip_indices={3},
    )
    assert res.enabled is True
    assert res.error is None
    assert res.count == 0
    assert res.prefilled_indices == []
    assert called == []



