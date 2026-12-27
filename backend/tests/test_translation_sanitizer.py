"""
Unit and regression tests for translation dual-text sanitization and purity enforcement.
Ensures contaminated lines like 'How are you -> Πως είσαι' or 'EN: ... EL: ...' are stripped
at every layer: parser, runner, corrector, and export reconstructor.
"""

import pytest
from utils.text_normalize import sanitize_translation_text
from utils.structured_output import parse_structured
from utils.llm_utils import parse_translations_from_text
from utils.source_clean import reconstruct_cleaned_srt
from adk_agents.translator_agent import build_translator_instruction, _spoken_greek_idioms_rule, _japanese_names_greek_rule


class TestSanitizeTranslationText:
    """Tests for sanitize_translation_text across all dual-format permutations."""

    def test_clean_input_unchanged(self):
        assert sanitize_translation_text("Πώς είσαι;") == "Πώς είσαι;"
        assert sanitize_translation_text("Καλημέρα κόσμε.") == "Καλημέρα κόσμε."
        assert sanitize_translation_text("") == ""
        assert sanitize_translation_text(None) == ""

    def test_arrow_delimiters(self):
        assert sanitize_translation_text("How are you -> Πως είσαι") == "Πως είσαι"
        assert sanitize_translation_text("How are you => Πως είσαι") == "Πως είσαι"
        assert sanitize_translation_text("How are you → Πως είσαι") == "Πως είσαι"
        assert sanitize_translation_text('"How are you" -> "Πως είσαι"') == "Πως είσαι"
        assert sanitize_translation_text("'How are you' => 'Πως είσαι'") == "Πως είσαι"

    def test_real_world_solo_leveling_cases(self):
        # Case 1: HTML italics on both sides
        s1 = "<i>An E-rank hunter volunteered to be a porter in an A-rank dungeon.</i> -> <i>Ένας κυνηγός βαθμίδας E προσφέρθηκε εθελοντικά να γίνει αχθοφόρος σε ένα μπουντρούμι βαθμίδας A.</i>"
        assert sanitize_translation_text(s1) == "<i>Ένας κυνηγός βαθμίδας E προσφέρθηκε εθελοντικά να γίνει αχθοφόρος σε ένα μπουντρούμι βαθμίδας A.</i>"

        # Case 2: ASS position tags on both sides
        s2 = r"{\an8}Anything besides this? -> {\an8}Κάτι άλλο εκτός από αυτό;"
        assert sanitize_translation_text(s2) == r"{\an8}Κάτι άλλο εκτός από αυτό;"

        # Case 3: Character name question
        s3 = "Hunter Cha? -> Κυνηγός Τσα;"
        assert sanitize_translation_text(s3) == "Κυνηγός Τσα;"

        # Case 4: Identical both sides
        s4 = "Λάθος στην ανίχνευση της μαγικής δύναμης; -> Λάθος στην ανίχνευση της μαγικής δύναμης;"
        assert sanitize_translation_text(s4) == "Λάθος στην ανίχνευση της μαγικής δύναμης;"

        # Case 5: Wrapped in italics across arrow
        s5 = "<i>How are you -> Πως είσαι</i>"
        assert sanitize_translation_text(s5) == "<i>Πως είσαι</i>"

        # Case 6: Wrapped in ASS position tag across arrow
        s6 = r"{\an8}Anything besides this? -> Κάτι άλλο εκτός από αυτό;"
        assert sanitize_translation_text(s6) == r"{\an8}Κάτι άλλο εκτός από αυτό;"

    def test_labeled_dual_text(self):
        # Single line EN: ... EL: ...
        assert sanitize_translation_text("EN: How are you EL: Πως είσαι") == "Πως είσαι"
        # Multi line
        assert sanitize_translation_text("EN: How are you\nEL: Πως είσαι") == "Πως είσαι"
        # With pipe
        assert sanitize_translation_text("English: How are you | Greek: Πως είσαι") == "Πως είσαι"
        # Bracketed labels
        assert sanitize_translation_text("[EN] How are you [EL] Πως είσαι") == "Πως είσαι"
        assert sanitize_translation_text("[EN] How are you [EL]: Πως είσαι") == "Πως είσαι"
        # Source / Target labels
        assert sanitize_translation_text("Source: How are you - Target: Πως είσαι") == "Πως είσαι"
        assert sanitize_translation_text("Original: How are you \n Translation: Πως είσαι") == "Πως είσαι"

    def test_single_target_prefixes(self):
        assert sanitize_translation_text("EL: Πως είσαι") == "Πως είσαι"
        assert sanitize_translation_text("Greek: Πως είσαι") == "Πως είσαι"
        assert sanitize_translation_text("Target: Πως είσαι") == "Πως είσαι"
        assert sanitize_translation_text("Translation: Πως είσαι") == "Πως είσαι"
        assert sanitize_translation_text("[EL] Πως είσαι") == "Πως είσαι"

    def test_dialogue_dashes_preserved(self):
        # Single line dialogue dash
        assert sanitize_translation_text("- How are you?") == "- How are you?"
        assert sanitize_translation_text("— Καλημέρα.") == "— Καλημέρα."
        # Dialogue dash after arrow
        assert sanitize_translation_text("- How are you? -> - Πως είσαι;") == "- Πως είσαι;"
        assert sanitize_translation_text("[EL] - Πως είσαι;") == "- Πως είσαι;"

    def test_multiline_support(self):
        # Arrows across multiple lines in a single cue
        raw = "How are you? -> Πώς είσαι;\nI am fine. -> Είμαι καλά."
        expected = "Πώς είσαι;\nΕίμαι καλά."
        assert sanitize_translation_text(raw) == expected

        # Multiline with dialogue dashes
        raw_dash = "- How are you? -> - Πώς είσαι;\n- Fine! -> - Καλά!"
        expected_dash = "- Πώς είσαι;\n- Καλά!"
        assert sanitize_translation_text(raw_dash) == expected_dash

    def test_vocabulary_preservation_no_false_positives(self):
        # Sentences starting with label words must NOT have their first words stripped
        assert sanitize_translation_text("Target acquired.") == "Target acquired."
        assert sanitize_translation_text("Greek cuisine is wonderful.") == "Greek cuisine is wonderful."
        assert sanitize_translation_text("Translation memory is active.") == "Translation memory is active."

    def test_outer_quotes_and_tags(self):
        # Outer quotes wrapping the whole arrow expression
        assert sanitize_translation_text('"How are you -> Πως είσαι"') == "Πως είσαι"
        assert sanitize_translation_text("'How are you -> Πως είσαι'") == "Πως είσαι"
        assert sanitize_translation_text("<b>How are you -> Πως είσαι</b>") == "<b>Πως είσαι</b>"

    def test_source_text_interaction(self):
        # Arrow that was intentionally in the source text must not be stripped
        assert sanitize_translation_text("MP: 100 -> 200", source_text="MP: 100 -> 200") == "MP: 100 -> 200"
        # Source text prefix stripped even without arrow
        assert sanitize_translation_text("Hunter Cha? - Κυνηγός Τσα;", source_text="Hunter Cha?") == "Κυνηγός Τσα;"

    def test_preserves_srt_timecodes(self):
        tc = "00:00:01,000 --> 00:00:04,000"
        assert sanitize_translation_text(tc) == tc

    def test_target_language_custom_labels(self):
        assert sanitize_translation_text("English: Hello | Spanish: Hola", target_lang="Spanish", target_lang_code="es") == "Hola"
        assert sanitize_translation_text("EN: Hello ES: Hola", target_lang="Spanish", target_lang_code="es") == "Hola"


class TestParserSanitization:
    """Tests that parsers automatically sanitize translations from raw model output."""

    def test_parse_structured_json_sanitizes(self):
        json_output = '{"lines": [{"i": 1, "t": "How are you -> Πως είσαι"}, {"i": 2, "t": "Fine, thanks."}]}'
        parsed = parse_structured(json_output, expected_count=2)
        assert len(parsed) == 2
        assert parsed[0]["text"] == "Πως είσαι"
        assert parsed[1]["text"] == "Fine, thanks."

    def test_parse_translations_from_text_pipe_sanitizes(self):
        text_output = "1| How are you -> Πως είσαι\n2| I am fine -> Είμαι καλά"
        parsed = parse_translations_from_text(text_output)
        assert len(parsed) == 2
        assert parsed[0]["text"] == "Πως είσαι"
        assert parsed[1]["text"] == "Είμαι καλά"

    def test_parse_translations_from_text_xml_sanitizes(self):
        text_output = '<line index="1">How are you -> Πως είσαι</line>\n<line index="2">Good</line>'
        parsed = parse_translations_from_text(text_output)
        assert len(parsed) == 2
        assert parsed[0]["text"] == "Πως είσαι"

    def test_parse_translations_from_text_colon_sanitizes(self):
        text_output = "1: How are you -> Πως είσαι\n2: All good"
        parsed = parse_translations_from_text(text_output)
        assert len(parsed) == 2
        assert parsed[0]["text"] == "Πως είσαι"


class TestReconstructCleanedSrtSanitization:
    """Tests that reconstruct_cleaned_srt strips dual translations at export/render level."""

    def test_reconstruct_cleaned_srt_cleans_dirty_data(self, tmp_path, monkeypatch):
        # Setup temporary project storage
        monkeypatch.setattr("utils.storage.PROJECTS_DIR", tmp_path)
        proj_dir = tmp_path / "TestProj" / "episodes" / "E01"
        proj_dir.mkdir(parents=True)

        raw_srt = "1\n00:00:01,000 --> 00:00:03,000\nHow are you?\n\n"
        (proj_dir / "original.srt").write_text(raw_srt, encoding="utf-8")
        meta = {
            "clean_to_orig_map": {"0": [0]},
            "original_filename": "original.srt",
        }
        import json
        (proj_dir / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")

        # Dirty cleaned_data containing contaminated translation
        cleaned_data = [{
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:03,000",
            "original": "How are you?",
            "translated": "How are you? -> Πώς είσαι;",
            "translations": {"el": "How are you? -> Πώς είσαι;"},
        }]

        out_srt = reconstruct_cleaned_srt("TestProj", "E01", cleaned_data, target_lang_code="el")
        cue_text_lines = [l for l in out_srt.splitlines() if not l.isdigit() and "-->" not in l and l.strip()]
        assert len(cue_text_lines) == 1
        assert cue_text_lines[0] == "Πώς είσαι;"
        assert "How are you?" not in cue_text_lines[0]
        assert "->" not in cue_text_lines[0]


class TestPromptInstructionsPurity:
    """Tests that prompts explicitly instruct against dual text and do not leak arrows."""

    def test_instructions_contain_purity_rule(self):
        for structured in (True, False):
            instr = build_translator_instruction("Greek", {"terms": []}, structured=structured)
            assert "TRANSLATION PURITY" in instr
            assert "NEVER repeat or include the original source text" in instr

    def test_idiom_rule_no_arrows(self):
        rule = _spoken_greek_idioms_rule("Greek")
        assert "->" not in rule
        assert "fair enough" in rule
        assert "πάσο" in rule

    def test_japanese_names_rule_no_arrows(self):
        rule = _japanese_names_greek_rule("Greek")
        assert "->" not in rule
        assert "Tanjiro" in rule
        assert "Τάντζιρο" in rule


class TestEdgeQuotePreservation:
    """Regression tests ensuring valid edge quotes and apostrophes are preserved."""

    def test_straight_quotes_preserved(self):
        assert sanitize_translation_text('"Καλημέρα", είπε.') == '"Καλημέρα", είπε.'
        assert sanitize_translation_text('Είπε "καλημέρα"') == 'Είπε "καλημέρα"'
        assert sanitize_translation_text('"Καλημέρα", είπε "ναι"') == '"Καλημέρα", είπε "ναι"'

    def test_curly_quotes_preserved(self):
        assert sanitize_translation_text('“Καλημέρα”, είπε.') == '“Καλημέρα”, είπε.'
        assert sanitize_translation_text('Είπε “καλημέρα”') == 'Είπε “καλημέρα”'
        assert sanitize_translation_text('“Καλημέρα”, είπε “ναι”') == '“Καλημέρα”, είπε “ναι”'

    def test_speaker_dash_quotes_preserved(self):
        assert sanitize_translation_text('- "Καλημέρα"') == '- "Καλημέρα"'
        assert sanitize_translation_text('- “Καλημέρα”') == '- “Καλημέρα”'
        assert sanitize_translation_text('— "Πώς είσαι;"') == '— "Πώς είσαι;"'

    def test_two_line_quotes_preserved(self):
        straight = '"Πρώτη γραμμή\nδεύτερη γραμμή."'
        assert sanitize_translation_text(straight) == straight

        curly = '“Πρώτη γραμμή\nδεύτερη γραμμή.”'
        assert sanitize_translation_text(curly) == curly

        italicized = '<i>"Πρώτη γραμμή</i>\n<i>δεύτερη γραμμή."</i>'
        assert sanitize_translation_text(italicized) == italicized

    def test_leading_and_trailing_apostrophes_preserved(self):
        assert sanitize_translation_text("'Cause I know.") == "'Cause I know."
        assert sanitize_translation_text("'Til tomorrow.") == "'Til tomorrow."
        assert sanitize_translation_text("Runnin'") == "Runnin'"
        assert sanitize_translation_text("My parents'") == "My parents'"
        assert sanitize_translation_text("'Ασε με") == "'Ασε με"
        assert sanitize_translation_text("'Cause he's runnin'") == "'Cause he's runnin'"

    def test_quoted_dual_format_leaks_still_unwrap(self):
        assert sanitize_translation_text('"How are you" -> "Πως είσαι"') == "Πως είσαι"
        assert sanitize_translation_text("'How are you -> Πως είσαι'") == "Πως είσαι"
        assert sanitize_translation_text('“How are you” -> “Πως είσαι”') == "Πως είσαι"
        assert sanitize_translation_text('"How are you -> Είπε "καλημέρα""') == 'Είπε "καλημέρα"'

    def test_parse_structured_preserves_edge_quotes(self):
        import json

        payload = json.dumps({
            "lines": [
                {"i": 1, "t": '"Καλημέρα", είπε "ναι"'},
                {"i": 2, "t": '- "Πώς είσαι;"'},
                {"i": 3, "t": '"Πρώτη γραμμή<br>δεύτερη γραμμή."'},
                {"i": 4, "t": "'Cause I know."},
                {"i": 5, "t": "My parents'"},
                {"i": 6, "t": '“Καλημέρα”, είπε “ναι”'},
            ]
        })
        parsed = parse_structured(payload, expected_count=6)
        assert [p["text"] for p in parsed] == [
            '"Καλημέρα", είπε "ναι"',
            '- "Πώς είσαι;"',
            '"Πρώτη γραμμή\nδεύτερη γραμμή."',
            "'Cause I know.",
            "My parents'",
            '“Καλημέρα”, είπε “ναι”',
        ]

    def test_parse_translations_from_text_preserves_edge_quotes(self):
        text_output = (
            '1| "Καλημέρα", είπε "ναι"\n'
            '2| - "Πώς είσαι;"\n'
            '3| "Πρώτη γραμμή<br>δεύτερη γραμμή."\n'
            "4| 'Cause I know.\n"
            "5| Runnin'\n"
            '6| “Καλημέρα”, είπε “ναι”'
        )
        parsed = parse_translations_from_text(text_output)
        assert [p["text"] for p in parsed] == [
            '"Καλημέρα", είπε "ναι"',
            '- "Πώς είσαι;"',
            '"Πρώτη γραμμή\nδεύτερη γραμμή."',
            "'Cause I know.",
            "Runnin'",
            '“Καλημέρα”, είπε “ναι”',
        ]

    @pytest.mark.asyncio
    async def test_translate_missing_line_with_context_preserves_edge_quotes(self, monkeypatch):
        from unittest.mock import AsyncMock
        from services.translation.line_recovery import _translate_missing_line_with_context

        monkeypatch.setattr("utils.storage.load_project_metadata", lambda _name: {})

        cases = [
            ('  "Καλημέρα", είπε "ναι"  ', '"Καλημέρα", είπε "ναι"'),
            ('  - "Πώς είσαι;"  ', '- "Πώς είσαι;"'),
            ('  “Πρώτη γραμμή\nδεύτερη γραμμή.”  ', '“Πρώτη γραμμή\nδεύτερη γραμμή.”'),
            ("  'Cause I know.  ", "'Cause I know."),
            ("  My parents'  ", "My parents'"),
            ('  "How are you" -> "Πως είσαι"  ', "Πως είσαι"),
        ]

        parsed_srt = [{"original": "Source line", "translated": ""}]
        for raw_output, expected in cases:
            monkeypatch.setattr("adk_agents.llm_factory.generate", AsyncMock(return_value=raw_output))
            result = await _translate_missing_line_with_context(
                project_name="TestProj",
                episode_name="E01",
                line_idx=0,
                parsed_srt=parsed_srt,
                translated_map={},
                target_lang_name="Greek",
                target_lang_code="el",
                model_name="gemini-2.5-flash",
                rate_limiter=None,
            )
            assert result == expected


class TestTightenedPrefixAndArrowRules:
    """Regression tests ensuring valid prefixes, stutters, and arrow expressions are preserved
    while real dual-format prompt leaks are still stripped."""

    @pytest.mark.parametrize("text, source_text, target_lang, target_lang_code", [
        ("El-Melloi II", None, None, None),
        ("El-Melloi II", "El-Melloi II", "Greek", "el"),
        ("Target: locked.", None, None, None),
        ("Target: locked.", "Target: locked.", "Greek", "el"),
        ("Target: locked.", "Target: locked.", "Spanish", "es"),
        ("Target: locked.", None, "Spanish", "es"),
        ("Greek-style salad", None, None, None),
        ("Greek-style salad", "Greek-style salad", "Greek", "el"),
        ("Es-espera, por favor!", "W-wait, please!", "Spanish", "es"),
        ("El - ¡No!", "He - No!", "Spanish", "es"),
        ("El - ¡No!", None, None, None),
        ("De-facto", "De-facto", "German", "de"),
        ("It-it's nothing!", "It-it's nothing!", "Italian", "it"),
        ("Target: bloqueado.", "Target: locked.", "Spanish", "es"),
        ("Target: κλειδωμένο.", "Target: locked.", "Greek", "el"),
        ("el: Πως είσαι", None, "Greek", "el"),
        ("EL-Πως είσαι", None, "Greek", "el"),
        ("EL - ¡No!", "He - No!", "Spanish", "es"),
    ])
    def test_valid_prefixes_stutters_and_labels_preserved(self, text, source_text, target_lang, target_lang_code):
        assert sanitize_translation_text(
            text,
            source_text=source_text,
            target_lang=target_lang,
            target_lang_code=target_lang_code,
        ) == text

    @pytest.mark.parametrize("text, source_text, target_lang, target_lang_code", [
        ("Τόκιο → Οσάκα", None, None, None),
        ("Τόκιο → Οσάκα", "", "Greek", "el"),
        ("Τόκιο → Οσάκα", "Tokyo to Osaka", "Greek", "el"),
        ("Επίπεδο 1 -> Επίπεδο 2", None, None, None),
        ("Επίπεδο 1 -> Επίπεδο 2", "", "Greek", "el"),
        ("Επίπεδο 1 -> Επίπεδο 2", "Level 1 to Level 2", "Greek", "el"),
        ("HP 100 => 50", None, None, None),
        ("HP 100 => 50", "", "Greek", "el"),
        ("HP 100 => 50", "HP drops from 100 to 50", "Greek", "el"),
        ("Tokyo -> Osaka", None, "Spanish", "es"),
        ("Tokyo -> Osaka", "Tokyo to Osaka", "Spanish", "es"),
    ])
    def test_valid_arrow_expressions_preserved(self, text, source_text, target_lang, target_lang_code):
        assert sanitize_translation_text(
            text,
            source_text=source_text,
            target_lang=target_lang,
            target_lang_code=target_lang_code,
        ) == text

    def test_real_leaks_still_stripped(self):
        # Cross-script arrow leak without source_text
        assert sanitize_translation_text("How are you -> Πως είσαι") == "Πως είσαι"
        # Source-matched Latin-to-Latin arrow leak
        assert sanitize_translation_text(
            "How are you? -> ¿Cómo estás?",
            source_text="How are you?",
            target_lang="Spanish",
            target_lang_code="es",
        ) == "¿Cómo estás?"
        # Identical A -> A echo
        assert sanitize_translation_text(
            "Tokyo -> Tokyo",
            source_text="Tokyo",
            target_lang="Spanish",
            target_lang_code="es",
        ) == "Tokyo"
        # Paired EN: ... EL: ... / ES: ... blocks
        assert sanitize_translation_text("EN: Hello\nEL: Γεια", target_lang="Greek", target_lang_code="el") == "Γεια"
        assert sanitize_translation_text("EN: Hello\nES: Hola", target_lang="Spanish", target_lang_code="es") == "Hola"
        # Bracketed and uppercase single-target labels
        assert sanitize_translation_text("[el] Πως είσαι", target_lang="Greek", target_lang_code="el") == "Πως είσαι"
        assert sanitize_translation_text("[es] Hola", target_lang="Spanish", target_lang_code="es") == "Hola"
        assert sanitize_translation_text("EL: Πως είσαι", target_lang="Greek", target_lang_code="el") == "Πως είσαι"
        assert sanitize_translation_text("EL - Πως είσαι", target_lang="Greek", target_lang_code="el") == "Πως είσαι"
        assert sanitize_translation_text("ES: Hola", target_lang="Spanish", target_lang_code="es") == "Hola"
        assert sanitize_translation_text("TGT: Πως είσαι", target_lang="Greek", target_lang_code="el") == "Πως είσαι"
        # Prose label with non-matching source / target script
        assert sanitize_translation_text(
            "Target: ¿Cómo estás?",
            source_text="How are you?",
            target_lang="Spanish",
            target_lang_code="es",
        ) == "¿Cómo estás?"
        assert sanitize_translation_text(
            "Target: Πως είσαι",
            source_text="How are you?",
            target_lang="Greek",
            target_lang_code="el",
        ) == "Πως είσαι"


class TestParserContextPropagation:
    """Tests that parse_structured and parse_translations_from_text forward optional
    source_lines, target_lang, and target_lang_code without breaking legacy callers."""

    def test_parse_structured_forwards_context(self):
        import json

        payload = json.dumps({
            "lines": [
                {"i": 1, "t": "El - ¡No!"},
                {"i": 2, "t": "Es-espera, por favor!"},
                {"i": 3, "t": "How are you? -> ¿Cómo estás?"},
                {"i": 4, "t": "Tokyo -> Osaka"},
            ]
        })
        parsed = parse_structured(
            payload,
            expected_count=4,
            source_lines=["He - No!", "W-wait, please!", "How are you?", "Tokyo to Osaka"],
            target_lang="Spanish",
            target_lang_code="es",
        )
        assert [p["text"] for p in parsed] == [
            "El - ¡No!",
            "Es-espera, por favor!",
            "¿Cómo estás?",
            "Tokyo -> Osaka",
        ]

    def test_parse_structured_fallback_forwards_context(self):
        raw_pipe = (
            "1| El - ¡No!\n"
            "2| How are you? -> ¿Cómo estás?\n"
            "3| HP 100 => 50"
        )
        parsed = parse_structured(
            raw_pipe,
            expected_count=3,
            source_lines=["He - No!", "How are you?", "HP drops from 100 to 50"],
            target_lang="Spanish",
            target_lang_code="es",
        )
        assert [p["text"] for p in parsed] == [
            "El - ¡No!",
            "¿Cómo estás?",
            "HP 100 => 50",
        ]

    def test_parse_translations_from_text_forwards_context_all_formats(self):
        sources = ["He - No!", "How are you?", "Target: locked."]

        pipe_out = "1| El - ¡No!\n2| How are you? -> ¿Cómo estás?\n3| Target: locked."
        assert [p["text"] for p in parse_translations_from_text(
            pipe_out, source_lines=sources, target_lang="Spanish", target_lang_code="es"
        )] == ["El - ¡No!", "¿Cómo estás?", "Target: locked."]

        xml_out = (
            '<line index="1">El - ¡No!</line>\n'
            '<line index="2">How are you? -> ¿Cómo estás?</line>\n'
            '<line index="3">Target: locked.</line>'
        )
        assert [p["text"] for p in parse_translations_from_text(
            xml_out, source_lines=sources, target_lang="Spanish", target_lang_code="es"
        )] == ["El - ¡No!", "¿Cómo estás?", "Target: locked."]

        colon_out = "1: El - ¡No!\n2: How are you? -> ¿Cómo estás?\n3: Target: locked."
        assert [p["text"] for p in parse_translations_from_text(
            colon_out, source_lines=sources, target_lang="Spanish", target_lang_code="es"
        )] == ["El - ¡No!", "¿Cómo estás?", "Target: locked."]


class TestLabeledPairGuardsAndAssPrefixes:
    """Regression tests for guarded labeled-pair matching, source guards, and ASS prefix stripping."""

    @pytest.mark.parametrize("text, source_text, target_lang, target_lang_code", [
        # Spanish and French hyphenated stutters
        ("En-en serio, es-espera!", "S-seriously, w-wait!", "Spanish", "es"),
        ("En-espera, es-esto es real?", "W-wait, i-is this real?", "Spanish", "es"),
        ("En-enfin, fr-franchement!", "W-well, fr-frankly!", "French", "fr"),
        ("En-encore, fr-frère...", "A-again, br-brother...", "French", "fr"),
        # Uppercase short codes with unspaced hyphens must not match
        ("EN-espera, ES-verdad", "W-wait, t-true", "Spanish", "es"),
        # Lowercase unbracketed short codes must not match
        ("en: espera es: verdad", "wait true", "Spanish", "es"),
        ("En - espera, es - verdad", "Wait, true", "Spanish", "es"),
        # Legitimate Source: / Target: dialogue guarded by source_text
        ("Source: unknown. Target: locked.", "Source: unknown. Target: locked.", "English", "en"),
        ("Source: unknown. Target: locked.", "Source: unknown. Target: locked.", "Spanish", "es"),
        ("Source: desconocido. Target: bloqueado.", "Source: unknown. Target: locked.", "Spanish", "es"),
        ("Source: άγνωστο. Target: κλειδωμένο.", "Source: unknown. Target: locked.", "Greek", "el"),
        ("Source: inconnu. Target: verrouillé.", "Source: unknown. Target: locked.", "French", "fr"),
        ("Source: unknown.\nTarget: locked.", "Source: unknown.\nTarget: locked.", "Spanish", "es"),
        # ASS-prefixed valid dialogue
        (r"{\an8}Target: locked.", r"{\an8}Target: locked.", "Greek", "el"),
        (r"{\an8}Target: κλειδωμένο.", r"{\an8}Target: locked.", "Greek", "el"),
        (r"{\an8}Source: άγνωστο. Target: κλειδωμένο.", r"{\an8}Source: unknown. Target: locked.", "Greek", "el"),
        (r"{\an8}El - ¡No!", r"{\an8}He - No!", "Spanish", "es"),
        (r"{\an8}Es-espera, por favor!", r"{\an8}W-wait, please!", "Spanish", "es"),
        (r"{\an8}MP: 100 -> 200", r"{\an8}MP: 100 -> 200", "Greek", "el"),
        # Lines containing only valid ASS override tags remain intact
        (r"{\an8}", None, "Greek", "el"),
        (r"{\an8}{\i1}", None, "Greek", "el"),
    ])
    def test_valid_stutters_labeled_dialogue_and_ass_lines_preserved(
        self, text, source_text, target_lang, target_lang_code
    ):
        assert sanitize_translation_text(
            text,
            source_text=source_text,
            target_lang=target_lang,
            target_lang_code=target_lang_code,
        ) == text

    @pytest.mark.parametrize("text, source_text, target_lang, target_lang_code, expected", [
        # Single ASS-prefixed leaks
        (r"{\an8}EL: Πώς είσαι;", "How are you?", "Greek", "el", r"{\an8}Πώς είσαι;"),
        (r"{\an8}Target: Πώς είσαι;", "How are you?", "Greek", "el", r"{\an8}Πώς είσαι;"),
        (r"{\an8}Target: ¿Cómo estás?", "How are you?", "Spanish", "es", r"{\an8}¿Cómo estás?"),
        (r"{\an8}[el] Πώς είσαι;", "How are you?", "Greek", "el", r"{\an8}Πώς είσαι;"),
        (r"{\an8}EN: Hello | EL: Γεια", "Hello", "Greek", "el", r"{\an8}Γεια"),
        (r"{\an8}Source: Hello - Target: Γεια", "Hello", "Greek", "el", r"{\an8}Γεια"),
        # Chained ASS-prefixed leaks
        (r"{\an8}{\i1}EL: Πώς είσαι;", "How are you?", "Greek", "el", r"{\an8}{\i1}Πώς είσαι;"),
        (r"{\an8}{\i1}Target: Πώς είσαι;", "How are you?", "Greek", "el", r"{\an8}{\i1}Πώς είσαι;"),
        (r"{\an8}{\i1}EN: Hello | ES: Hola", "Hello", "Spanish", "es", r"{\an8}{\i1}Hola"),
        # ASS-prefixed arrow leaks without duplicating ASS prefix on Step J re-attachment
        (r"{\an8}Anything besides this? -> {\an8}Κάτι άλλο;", "Anything besides this?", "Greek", "el", r"{\an8}Κάτι άλλο;"),
        (r"{\an8}{\i1}Anything besides this? -> {\an8}{\i1}Κάτι άλλο;", "Anything besides this?", "Greek", "el", r"{\an8}{\i1}Κάτι άλλο;"),
        (r"{\an8}How are you? -> ¿Cómo estás?", r"{\an8}How are you?", "Spanish", "es", r"{\an8}¿Cómo estás?"),
        # Malformed nested ASS tags must not match Step C or be re-attached
        (r"{\an8{\i1}Anything besides this? -> Κάτι άλλο;", "Anything besides this?", "Greek", "el", "Κάτι άλλο;"),
        # Real dual-format leaks still stripped
        ("[en] How are you [el]: Πώς είσαι;", "How are you", "Greek", "el", "Πώς είσαι;"),
        ("[src]=Hello [tgt]=Hola", "Hello", "Spanish", "es", "Hola"),
        ("EN - Hello | ES - Hola", "Hello", "Spanish", "es", "Hola"),
        ("EN: Hello\nES: Hola", "Hello", "Spanish", "es", "Hola"),
        ("Source: Hello - Target: Γεια", "Hello", "Greek", "el", "Γεια"),
        ("Original: Hello\nTranslation: Hola", "Hello", "Spanish", "es", "Hola"),
    ])
    def test_ass_prefixed_and_dual_format_leaks_stripped(
        self, text, source_text, target_lang, target_lang_code, expected
    ):
        assert sanitize_translation_text(
            text,
            source_text=source_text,
            target_lang=target_lang,
            target_lang_code=target_lang_code,
        ) == expected


class TestSanitizerPrecompilationAndCaching:
    """Equivalence and regression tests for precompiled sanitizer regexes and bounded language caching."""

    def test_multilanguage_label_parity(self):
        cases = [
            # Default unspecified target language falls back to Greek labels
            ("EN: Hello\nEL: Γεια", None, None, None, "Γεια"),
            ("Greek: Πως είσαι", None, None, None, "Πως είσαι"),
            ("[EL] - Πως είσαι;", None, None, None, "- Πως είσαι;"),
            # Explicit Greek (including whitespace-padded lang/code)
            ("EN: Hello\nEL: Γεια", "Hello", " Greek ", " el ", "Γεια"),
            ("EL: Καλημέρα", "Good morning", "Greek", None, "Καλημέρα"),
            ("EL: Καλημέρα", "Good morning", None, "el", "Καλημέρα"),
            # Spanish / German / Italian / French / Japanese
            ("English: Hello | Spanish: Hola", "Hello", "Spanish", "es", "Hola"),
            ("ES: Hola", "Hello", "Spanish", "es", "Hola"),
            ("[es] Hola", "Hello", "Spanish", "es", "Hola"),
            ("EN: Hello\nDE: Hallo", "Hello", "German", "de", "Hallo"),
            ("DE: Hallo", "Hello", "German", "de", "Hallo"),
            ("EN: Hello | IT: Ciao", "Hello", "Italian", "it", "Ciao"),
            ("EN: Hello\nFR: Bonjour", "Hello", "French", "fr", "Bonjour"),
            ("EN: Hello\nJA: こんにちは", "Hello", "Japanese", "ja", "こんにちは"),
            ("Japanese: こんにちは", "Hello", "Japanese", "ja", "こんにちは"),
            # Cross-language isolation: Spanish label is untouched when target is Greek
            ("ES: Hola", "ES: Hola", "Greek", "el", "ES: Hola"),
            # Dynamic cue-specific branches preserved
            ("MP: 100 -> 200 -> ΜΠ: 100 -> 200", "MP: 100 -> 200", "Greek", "el", "ΜΠ: 100 -> 200"),
            ("Target: locked.", "Target: locked.", "Spanish", "es", "Target: locked."),
        ]
        for text, source, target_lang, target_code, expected in cases:
            assert sanitize_translation_text(
                text,
                source_text=source,
                target_lang=target_lang,
                target_lang_code=target_code,
            ) == expected

    def test_hot_path_does_not_call_re_compile_per_cue(self, monkeypatch):
        import re
        from utils import text_normalize

        # Warm the language pattern cache for Greek and Spanish
        sanitize_translation_text("Καλημέρα", target_lang="Greek", target_lang_code="el")
        sanitize_translation_text("Hola", target_lang="Spanish", target_lang_code="es")
        sanitize_translation_text("Καλημέρα")

        compile_calls = 0
        real_compile = re.compile

        def counting_compile(*args, **kwargs):
            nonlocal compile_calls
            compile_calls += 1
            return real_compile(*args, **kwargs)

        monkeypatch.setattr(text_normalize.re, "compile", counting_compile)

        cues = [
            ("Καλημέρα κόσμε.", "Good morning world.", "Greek", "el"),
            ("How are you -> Πως είσαι", "How are you", "Greek", "el"),
            ("<i>How are you -> Πως είσαι</i>", "<i>How are you</i>", "Greek", "el"),
            (r"{\an8}Anything besides this? -> {\an8}Κάτι άλλο;", "Anything besides this?", "Greek", "el"),
            ("EN: Hello\nEL: Γεια", "Hello", "Greek", "el"),
            ("EN: Hello EL: Γεια", "Hello", "Greek", "el"),
            ("[el] Πως είσαι", "How are you", "Greek", "el"),
            ("EL: Πως είσαι", "How are you", "Greek", "el"),
            ("How are you? -> Πώς είσαι;\nI am fine. -> Είμαι καλά.", "How are you?\nI am fine.", "Greek", "el"),
            ("00:00:01,000 --> 00:00:04,000", None, "Greek", "el"),
            ("EN: Hello\nES: Hola", "Hello", "Spanish", "es"),
            ("How are you? -> ¿Cómo estás?", "How are you?", "Spanish", "es"),
            ("ES: Hola", "Hello", "Spanish", "es"),
            ('"How are you" -> "Πως είσαι"', "How are you", None, None),
        ]

        for _ in range(5):
            for text, source, t_lang, t_code in cues:
                sanitize_translation_text(
                    text,
                    source_text=source,
                    target_lang=t_lang,
                    target_lang_code=t_code,
                )

        assert compile_calls == 0

    def test_language_pattern_cache_is_bounded(self):
        from utils.text_normalize import _get_target_lang_sanitizer_patterns

        info = _get_target_lang_sanitizer_patterns.cache_info()
        assert info.maxsize is not None and info.maxsize > 0

        for i in range(info.maxsize + 50):
            sanitize_translation_text(
                "Hello world",
                target_lang=f"CustomLang{i}",
                target_lang_code=f"x{i}",
            )

        after = _get_target_lang_sanitizer_patterns.cache_info()
        assert after.currsize <= after.maxsize


class TestMarkdownFencesAndMultilineParsing:
    """Regression tests for markdown code fence stripping, post-fence commentary,
    and newline preservation in parse_translations_from_text."""

    @pytest.mark.parametrize("open_fence, close_fence", [
        ("```", "```"),
        ("```text", "```"),
        ("```srt", "```"),
        ("````plaintext", "````"),
        ("~~~", "~~~"),
        ("~~~text", "~~~"),
    ])
    def test_fenced_pipe_replies_ignore_backticks_and_tildes(self, open_fence, close_fence):
        raw = (
            f"{open_fence}\n"
            "1| Πρώτη γραμμή.\n"
            "2| Δεύτερη γραμμή.\n"
            f"{close_fence}"
        )
        parsed = parse_translations_from_text(raw)
        assert parsed == [
            {"index": 1, "text": "Πρώτη γραμμή."},
            {"index": 2, "text": "Δεύτερη γραμμή."},
        ]

    @pytest.mark.parametrize("open_fence, close_fence, sep", [
        ("```", "```", ":"),
        ("```text", "```", "."),
        ("~~~", "~~~", ":"),
        ("~~~srt", "~~~", "."),
    ])
    def test_fenced_colon_and_dot_replies_ignore_backticks_and_tildes(self, open_fence, close_fence, sep):
        raw = (
            f"{open_fence}\n"
            f"1{sep} Πρώτη γραμμή.\n"
            f"2{sep} Δεύτερη γραμμή.\n"
            f"{close_fence}"
        )
        parsed = parse_translations_from_text(raw)
        assert parsed == [
            {"index": 1, "text": "Πρώτη γραμμή."},
            {"index": 2, "text": "Δεύτερη γραμμή."},
        ]

    def test_trailing_post_fence_commentary_not_appended(self):
        pipe_raw = (
            "```text\n"
            "1| Καλημέρα.\n"
            "2| Πώς είσαι;\n"
            "```\n"
            "Note: Fixed punctuation on line 2.\n"
            "Let me know if you need any other changes."
        )
        assert parse_translations_from_text(pipe_raw) == [
            {"index": 1, "text": "Καλημέρα."},
            {"index": 2, "text": "Πώς είσαι;"},
        ]

        colon_raw = (
            "~~~\n"
            "1: Καλημέρα.\n"
            "2: Πώς είσαι;\n"
            "~~~\n"
            "All issues have been resolved."
        )
        assert parse_translations_from_text(colon_raw) == [
            {"index": 1, "text": "Καλημέρα."},
            {"index": 2, "text": "Πώς είσαι;"},
        ]

    def test_pipe_multiline_two_speaker_dialogue_preserves_newlines(self):
        raw = (
            "```\n"
            "1| - Πού πας;\n"
            "- Στο σπίτι.\n"
            "2| Κατάλαβα.\n"
            "```"
        )
        parsed = parse_translations_from_text(raw)
        assert parsed == [
            {"index": 1, "text": "- Πού πας;\n- Στο σπίτι."},
            {"index": 2, "text": "Κατάλαβα."},
        ]

        # Also handle empty first line after N| followed by two speaker lines
        raw_next_line = (
            "1|\n"
            "- Πού πας;\n"
            "- Στο σπίτι.\n"
        )
        assert parse_translations_from_text(raw_next_line) == [
            {"index": 1, "text": "- Πού πας;\n- Στο σπίτι."},
        ]

    def test_inline_backticks_and_tildes_not_treated_as_fences(self):
        raw = (
            "1| Πρώτη γραμμή\n"
            "`δεύτερη` γραμμή\n"
            "2| Τρίτη γραμμή\n"
            "~τέταρτη~ γραμμή"
        )
        parsed = parse_translations_from_text(raw)
        assert parsed == [
            {"index": 1, "text": "Πρώτη γραμμή\n`δεύτερη` γραμμή"},
            {"index": 2, "text": "Τρίτη γραμμή\n~τέταρτη~ γραμμή"},
        ]

    def test_pipe_preserves_duplicate_indices_and_sanitizes_each(self):
        raw = (
            "1| Πρώτη γραμμή.\n"
            "2| How are you -> Δεύτερη Α<br>συνέχεια\n"
            "2| Δεύτερη Β.\n"
        )
        parsed = parse_translations_from_text(raw)
        assert parsed == [
            {"index": 1, "text": "Πρώτη γραμμή."},
            {"index": 2, "text": "Δεύτερη Α\nσυνέχεια"},
            {"index": 2, "text": "Δεύτερη Β."},
        ]

    def test_pipe_duplicate_index_multiline_continuation_attaches_to_latest_entry(self):
        raw = (
            "1| Πρώτη γραμμή.\n"
            "2| Δεύτερη Α.\n"
            "2| Δεύτερη Β.\n"
            "Συνέχεια της δεύτερης Β.\n"
        )
        parsed = parse_translations_from_text(raw)
        assert parsed == [
            {"index": 1, "text": "Πρώτη γραμμή."},
            {"index": 2, "text": "Δεύτερη Α."},
            {"index": 2, "text": "Δεύτερη Β.\nΣυνέχεια της δεύτερης Β."},
        ]

        # Empty text right after duplicate N| followed by continuation lines
        raw_empty_dup = (
            "1| Πρώτη γραμμή.\n"
            "2| Δεύτερη Α.\n"
            "2|\n"
            "- Πρώτη ατάκα.\n"
            "- Δεύτερη ατάκα.\n"
        )
        assert parse_translations_from_text(raw_empty_dup) == [
            {"index": 1, "text": "Πρώτη γραμμή."},
            {"index": 2, "text": "Δεύτερη Α."},
            {"index": 2, "text": "- Πρώτη ατάκα.\n- Δεύτερη ατάκα."},
        ]

    def test_pipe_duplicate_indices_inside_markdown_fences_ignore_trailing_commentary(self):
        raw = (
            "```text\n"
            "1| Καλημέρα.\n"
            "2| Πρώτη εκδοχή.\n"
            "2| Δεύτερη εκδοχή.\n"
            "Συνέχεια εντός φράχτη.\n"
            "```\n"
            "Note: trailing commentary after closing fence."
        )
        assert parse_translations_from_text(raw) == [
            {"index": 1, "text": "Καλημέρα."},
            {"index": 2, "text": "Πρώτη εκδοχή."},
            {"index": 2, "text": "Δεύτερη εκδοχή.\nΣυνέχεια εντός φράχτη."},
        ]

class TestSourceSeparatorWhitespaceBoundaries:
    """Regression tests ensuring Step F requires whitespace boundaries around single-char separators."""

    @pytest.mark.parametrize("text, source_text, target_lang, target_lang_code", [
        # Hyphenated compounds
        ("Tokyo-3", "Tokyo", "English", "en"),
        ("Tokyo-3", "Tokyo", "Greek", "el"),
        ("Naruto-kun", "Naruto", "English", "en"),
        ("Naruto-kun", "Naruto", "Spanish", "es"),
        ("New York-style pizza", "New York", "English", "en"),
        # Slash-delimited values
        ("Unit 01/02", "Unit 01", "English", "en"),
        ("2024/05/01", "2024", "English", "en"),
        # Colon-separated titles
        ("Star Wars: A New Hope", "Star Wars", "English", "en"),
        ("Episode 1: The Beginning", "Episode 1", "English", "en"),
        # Multiline compounds
        ("Alex-kun\nGood morning", "Alex", "English", "en"),
        ("Alex-kun\nΚαλημέρα", "Alex\nGood morning", "Greek", "el"),
        # Single-sided whitespace around single-char separator must not strip
        ("Hunter Cha- Κυνηγός Τσα", "Hunter Cha", "Greek", "el"),
        ("Hunter Cha -Κυνηγός Τσα", "Hunter Cha", "Greek", "el"),
        # Trailing-whitespace-only after separator must not strip to empty
        ("Hunter Cha? -", "Hunter Cha?", "Greek", "el"),
        # Quote-only source lines must not match empty prefixes
        ("-> Hello", '"""', "English", "en"),
        ("-> Hello", "'''", "English", "en"),
        ("→ Hello", '" "', "English", "en"),
    ])
    def test_compounds_dates_titles_and_edge_cases_preserved(
        self, text, source_text, target_lang, target_lang_code
    ):
        assert sanitize_translation_text(
            text,
            source_text=source_text,
            target_lang=target_lang,
            target_lang_code=target_lang_code,
        ) == text

    @pytest.mark.parametrize("text, source_text, target_lang, target_lang_code, expected", [
        # Spaced single-character source echoes
        ("Hunter Cha? - Κυνηγός Τσα;", "Hunter Cha?", "Greek", "el", "Κυνηγός Τσα;"),
        ("Hunter Cha? | Κυνηγός Τσα;", "Hunter Cha?", "Greek", "el", "Κυνηγός Τσα;"),
        ("Hunter Cha? = Κυνηγός Τσα;", "Hunter Cha?", "Greek", "el", "Κυνηγός Τσα;"),
        ("Hunter Cha? / Κυνηγός Τσα;", "Hunter Cha?", "Greek", "el", "Κυνηγός Τσα;"),
        ("Hunter Cha? : Κυνηγός Τσα;", "Hunter Cha?", "Greek", "el", "Κυνηγός Τσα;"),
        # Latin-to-Latin spaced source echoes
        ("How are you? - ¿Cómo estás?", "How are you?", "Spanish", "es", "¿Cómo estás?"),
        ("How are you? | ¿Cómo estás?", "How are you?", "Spanish", "es", "¿Cómo estás?"),
        ("How are you? = ¿Cómo estás?", "How are you?", "Spanish", "es", "¿Cómo estás?"),
        ("How are you? / ¿Cómo estás?", "How are you?", "Spanish", "es", "¿Cómo estás?"),
        ("How are you? : ¿Cómo estás?", "How are you?", "Spanish", "es", "¿Cómo estás?"),
        # Arrow source echoes (with and without spaces)
        ("Hunter Cha? -> Κυνηγός Τσα;", "Hunter Cha?", "Greek", "el", "Κυνηγός Τσα;"),
        ("Hunter Cha?->Κυνηγός Τσα;", "Hunter Cha?", "Greek", "el", "Κυνηγός Τσα;"),
        ("Hunter Cha? => Κυνηγός Τσα;", "Hunter Cha?", "Greek", "el", "Κυνηγός Τσα;"),
        ("Hunter Cha? → Κυνηγός Τσα;", "Hunter Cha?", "Greek", "el", "Κυνηγός Τσα;"),
        ("How are you?->¿Cómo estás?", "How are you?", "Spanish", "es", "¿Cómo estás?"),
    ])
    def test_spaced_source_echoes_and_arrows_still_stripped(
        self, text, source_text, target_lang, target_lang_code, expected
    ):
        assert sanitize_translation_text(
            text,
            source_text=source_text,
            target_lang=target_lang,
            target_lang_code=target_lang_code,
        ) == expected


class TestTagNestingAndMarkedUpLabeledBlocks:
    """Regression tests for outer-HTML/inner-ASS tag nesting and markup-prefixed multiline labeled blocks."""

    @pytest.mark.parametrize("text, source_text, target_lang, target_lang_code, expected", [
        # Outer HTML + inner ASS arrow leak without reordering or duplicating ASS prefix
        (r"<i>{\an8}Hello -> {\an8}Γεια</i>", r"<i>{\an8}Hello</i>", "Greek", "el", r"<i>{\an8}Γεια</i>"),
        # Clean line with outer HTML + inner ASS preserves original nesting
        (r"<i>{\an8}Γεια</i>", r"<i>{\an8}Hello</i>", "Greek", "el", r"<i>{\an8}Γεια</i>"),
        # Multiline labeled block wrapped in outer HTML
        ("<i>EN: Hello\nEL: Γεια</i>", "<i>Hello</i>", "Greek", "el", "<i>Γεια</i>"),
        # Multiline labeled block prefixed with ASS override tag
        (r"{\an8}EN: Hello" + "\nEL: Γεια", r"{\an8}Hello", "Greek", "el", r"{\an8}Γεια"),
        # Multiline labeled block with both outer HTML and inner ASS override tag
        (r"<i>{\an8}EN: Hello" + "\nEL: Γεια</i>", r"<i>{\an8}Hello</i>", "Greek", "el", r"<i>{\an8}Γεια</i>"),
        # Target line already carries ASS prefix: do not duplicate on re-attachment
        (r"{\an8}EN: Hello" + "\n" + r"EL: {\an8}Γεια", r"{\an8}Hello", "Greek", "el", r"{\an8}Γεια"),
        (r"<i>{\an8}EN: Hello" + "\n" + r"EL: {\an8}Γεια</i>", r"<i>{\an8}Hello</i>", "Greek", "el", r"<i>{\an8}Γεια</i>"),
        # Mid-block closing HTML tags must not be treated as a single outer wrapper
        ("<i>A</i>\n<i>B</i>", "<i>A</i>\n<i>B</i>", "Greek", "el", "<i>A</i>\n<i>B</i>"),
        # Legitimate source-guarded labeled pairs wrapped in HTML/ASS stay intact
        (
            "<i>Source: άγνωστο.\nTarget: κλειδωμένο.</i>",
            "<i>Source: unknown.\nTarget: locked.</i>",
            "Greek",
            "el",
            "<i>Source: άγνωστο.\nTarget: κλειδωμένο.</i>",
        ),
        (
            r"<i>{\an8}Source: άγνωστο." + "\nTarget: κλειδωμένο.</i>",
            r"<i>{\an8}Source: unknown." + "\nTarget: locked.</i>",
            "Greek",
            "el",
            r"<i>{\an8}Source: άγνωστο." + "\nTarget: κλειδωμένο.</i>",
        ),
    ])
    def test_tag_nesting_and_labeled_blocks(
        self, text, source_text, target_lang, target_lang_code, expected
    ):
        assert sanitize_translation_text(
            text,
            source_text=source_text,
            target_lang=target_lang,
            target_lang_code=target_lang_code,
        ) == expected

    @pytest.mark.parametrize("raw_output, source_text", [
        (r"<i>{\an8}Hello -> {\an8}Γεια</i>", r"<i>{\an8}Hello</i>"),
        (r"<i>{\an8}Γεια</i>", r"<i>{\an8}Hello</i>"),
        ("<i>EN: Hello\nEL: Γεια</i>", "<i>Hello</i>"),
        (r"{\an8}EN: Hello" + "\nEL: Γεια", r"{\an8}Hello"),
        (r"<i>{\an8}EN: Hello" + "\nEL: Γεια</i>", r"<i>{\an8}Hello</i>"),
        (r"{\an8}<i>Hello -> Γεια</i>", r"{\an8}<i>Hello</i>"),
        (r"{\an8}<i>EN: Hello" + "\nEL: Γεια</i>", r"{\an8}<i>Hello</i>"),
        (r"{\an8}Hello -> {\i1}Γεια", r"{\an8}{\i1}Hello"),
        ("<i>Hello -> Γεια\nWorld -> Κόσμε</i>", "<i>Hello\nWorld</i>"),
        ("<i>12| Γεια σου</i>", "<i>Hello</i>"),
        (r"{\an8}<i>EN: Hello CURRENT: Γεια CORRECTED: Καλημέρα</i>", r"{\an8}<i>Hello</i>"),
    ])
    def test_sanitized_marked_up_outputs_pass_validate_line(self, raw_output, source_text):
        from utils.qc_funnel import validate_line

        sanitized = sanitize_translation_text(
            raw_output,
            source_text=source_text,
            target_lang="Greek",
            target_lang_code="el",
        )
        assert validate_line(source_text, sanitized, "el") == []


class TestTagNestingOrderLeakOrderAndGreekCodes:
    """Regression tests for order-preserving HTML/ASS nesting, markup-wrapped leaks, and Greek code variants."""

    @pytest.mark.parametrize("text, source_text, target_lang, target_lang_code, expected", [
        # ASS outside HTML: arrow leaks and labeled blocks preserve outer ASS + inner HTML
        (r"{\an8}<i>Hello -> Γεια</i>", r"{\an8}<i>Hello</i>", "Greek", "el", r"{\an8}<i>Γεια</i>"),
        (r"{\an8}<i>EN: Hello" + "\nEL: Γεια</i>", r"{\an8}<i>Hello</i>", "Greek", "el", r"{\an8}<i>Γεια</i>"),
        (r"{\an8}<i>Hello</i> -> {\an8}<i>Γεια</i>", r"{\an8}<i>Hello</i>", "Greek", "el", r"{\an8}<i>Γεια</i>"),
        # Distinct inline ASS tag after {\an8} must not drop {\an8}
        (r"{\an8}Hello -> {\i1}Γεια", r"{\an8}{\i1}Hello", "Greek", "el", r"{\an8}{\i1}Γεια"),
        (r"{\an8}EN: Hello" + "\n" + r"EL: {\i1}Γεια", r"{\an8}{\i1}Hello", "Greek", "el", r"{\an8}{\i1}Γεια"),
        # Duplicate {\an8} suppression still holds
        (r"{\an8}Hello -> {\an8}Γεια", r"{\an8}Hello", "Greek", "el", r"{\an8}Γεια"),
        # Cue-wide multi-line HTML wrappers unwrap before line splitting and reattach cleanly
        ("<i>Hello -> Γεια\nWorld -> Κόσμε</i>", "<i>Hello\nWorld</i>", "Greek", "el", "<i>Γεια\nΚόσμε</i>"),
        (
            r"{\an8}<i>Hello -> Γεια" + "\nWorld -> Κόσμε</i>",
            r"{\an8}<i>Hello" + "\nWorld</i>",
            "Greek",
            "el",
            r"{\an8}<i>Γεια" + "\nΚόσμε</i>",
        ),
        # Separate per-line HTML tags must not be treated as a single cue-wide wrapper
        ("<i>Hello -> Γεια</i>\n<i>World -> Κόσμε</i>", "<i>Hello</i>\n<i>World</i>", "Greek", "el", "<i>Γεια</i>\n<i>Κόσμε</i>"),
        # Markup-wrapped prompt leaks are salvaged while preserving outer markup
        ("<i>12| Γεια σου</i>", "<i>Hello</i>", "Greek", "el", "<i>Γεια σου</i>"),
        (r"{\an8}12| Γεια σου", r"{\an8}Hello", "Greek", "el", r"{\an8}Γεια σου"),
        (r"<i>{\an8}12| Γεια σου</i>", r"<i>{\an8}Hello</i>", "Greek", "el", r"<i>{\an8}Γεια σου</i>"),
        (
            r"<i>{\an8}EN: Hello CURRENT: Γεια CORRECTED: Καλημέρα</i>",
            r"<i>{\an8}Hello</i>",
            "Greek",
            "el",
            r"<i>{\an8}Καλημέρα</i>",
        ),
        (
            r"{\an8}<i>EN: Hello CURRENT: Γεια CORRECTED: Καλημέρα</i>",
            r"{\an8}<i>Hello</i>",
            "Greek",
            "el",
            r"{\an8}<i>Καλημέρα</i>",
        ),
        # Legitimate numbered source wrapped in markup stays protected
        ("<i>12| Hello</i>", "<i>12| Hello</i>", "Greek", "el", "<i>12| Hello</i>"),
        # Unsalvageable markup-wrapped prompt leaks return empty string (never bare tags)
        ("<i>[prev] Previous line</i>", "<i>Hello</i>", "Greek", "el", ""),
        (r"{\an8}[prev] Previous line", r"{\an8}Hello", "Greek", "el", ""),
        ("<i>[S01E04] Previously on the show</i>", "<i>Hello</i>", "Greek", "el", ""),
        ("<i>12| Wrong English line</i>", "<i>Hello</i>", "Greek", "el", ""),
    ])
    def test_order_preserving_markup_and_wrapped_leaks(
        self, text, source_text, target_lang, target_lang_code, expected
    ):
        assert sanitize_translation_text(
            text,
            source_text=source_text,
            target_lang=target_lang,
            target_lang_code=target_lang_code,
        ) == expected

    @pytest.mark.parametrize("code", ["el", "EL", "ell", "gre", "grk", "el-GR"])
    def test_greek_question_marks_across_greek_code_variants(self, code):
        assert sanitize_translation_text(
            "<i>Πώς είσαι?</i>",
            source_text="<i>How are you?</i>",
            target_lang_code=code,
        ) == "<i>Πώς είσαι;</i>"

    @pytest.mark.parametrize("code", ["es", "ES", "spa"])
    def test_non_greek_codes_keep_latin_question_mark(self, code):
        assert sanitize_translation_text(
            "¿Cómo estás?",
            source_text="How are you?",
            target_lang_code=code,
        ) == "¿Cómo estás?"


class TestTextRepairFalseLeakPrevention:
    """Regression tests ensuring salvage_leak does not wipe valid dual-format or marked-up numeric cues."""

    @pytest.mark.parametrize("text, source_text, target_lang, target_lang_code, expected", [
        # Lowercase prose words matching reviewer label names inside dual-format cues
        (
            "EN: The issue: power is out.\nEL: Το πρόβλημα: κόπηκε το ρεύμα.",
            "The issue: power is out.",
            "Greek",
            "el",
            "Το πρόβλημα: κόπηκε το ρεύμα.",
        ),
        (
            "EN: Current: 5A\nEL: Ρεύμα: 5A",
            "Current: 5A",
            "Greek",
            "el",
            "Ρεύμα: 5A",
        ),
        # Script-neutral dual-format pairs in non-Latin target languages
        ("EN: OK\nEL: OK", "OK", "Greek", "el", "OK"),
        ("EN: OK EL: OK", "OK", "Greek", "el", "OK"),
        ("EN: 100% | Greek: 100%", "100%", "Greek", "el", "100%"),
        ("EN: OK\nJA: OK", "OK", "Japanese", "ja", "OK"),
        # Numbered cues with ASS or HTML markup wrapping numeric/symbol text
        (r"12| {\an8}100%", "100%", "Greek", "el", r"{\an8}100%"),
        ('12| <font color="#fff">100%</font>', "100%", "Greek", "el", '<font color="#fff">100%</font>'),
        ("12| <i>100%</i>", "100%", "Greek", "el", "<i>100%</i>"),
    ])
    def test_valid_cues_not_wiped_by_salvage_leak(
        self, text, source_text, target_lang, target_lang_code, expected
    ):
        assert sanitize_translation_text(
            text,
            source_text=source_text,
            target_lang=target_lang,
            target_lang_code=target_lang_code,
        ) == expected

    @pytest.mark.parametrize("text, source_text, target_lang, target_lang_code", [
        # Lone EN: echo without a target label or arrow
        ("EN: OK", "OK", "Greek", "el"),
        ("EN: Where were you?", "Where were you?", "Greek", "el"),
        ("EN: Target: locked.", "Target: locked.", "Greek", "el"),
        # Uppercase reviewer block without a correction
        ("EN: Hi CURRENT: Hi ISSUES: untranslated", "Hi", "Greek", "el"),
        # Numbered cue with real English words inside markup
        (r"12| {\an8}Hello there", "Hello there", "Greek", "el"),
        ('12| <font color="#fff">Hello there</font>', "Hello there", "Greek", "el"),
    ])
    def test_real_leaks_still_clear_to_empty(
        self, text, source_text, target_lang, target_lang_code
    ):
        assert sanitize_translation_text(
            text,
            source_text=source_text,
            target_lang=target_lang,
            target_lang_code=target_lang_code,
        ) == ""







