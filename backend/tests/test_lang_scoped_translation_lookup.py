"""Regression tests for centralized language-scoped translation lookup.

Covers all five failure paths where primary-language (e.g. Greek) text leaked into
secondary-language (e.g. French) exports, conformance, SRT companions, alignment
auditing, and line recovery, while preserving legacy single-language behavior.
"""

import copy
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from services.translation.export_formatter import (
    _apply_output_conformance,
    _ass_rows_to_srt,
    _has_translated_srt_sibling,
    _write_plain_srt_companion,
    auto_export_translated_subtitle,
)
from services.translation.line_recovery import (
    _retranslate_minority_lines,
    _translate_missing_line_with_context,
)
from utils import alignment_audit, source_clean, storage, subtitle_io
from utils.srt_parser import reconstruct_srt
from utils.translation_lookup import get_entry_translation, set_entry_translation


# ---------------------------------------------------------------------------
# 0. Shared helper unit tests
# ---------------------------------------------------------------------------


class TestGetEntryTranslation:
    def test_returns_requested_language_from_translations_dict(self):
        entry = {
            "original": "Hello",
            "translated": "Γεια σου",
            "translations": {"el": "Γεια σου", "fr": "Bonjour"},
        }
        assert get_entry_translation(entry, "fr", primary_lang_code="el") == "Bonjour"
        assert get_entry_translation(entry, "fr") == "Bonjour"
        assert get_entry_translation(entry, "el", primary_lang_code="el") == "Γεια σου"

    def test_missing_or_empty_secondary_key_returns_empty_string(self):
        entry_missing = {
            "original": "Hello",
            "translated": "Γεια σου",
            "translations": {"el": "Γεια σου"},
        }
        entry_empty = {
            "original": "Hello",
            "translated": "Γεια σου",
            "translations": {"el": "Γεια σου", "fr": ""},
        }
        assert get_entry_translation(entry_missing, "fr", primary_lang_code="el") == ""
        assert get_entry_translation(entry_missing, "fr") == ""
        assert get_entry_translation(entry_empty, "fr", primary_lang_code="el") == ""
        assert get_entry_translation(entry_empty, "fr") == ""

    def test_primary_language_falls_back_to_translated_when_slot_empty(self):
        entry = {
            "original": "Hello",
            "translated": "Γεια σου",
            "translations": {},
        }
        assert get_entry_translation(entry, "el", primary_lang_code="el") == "Γεια σου"
        assert get_entry_translation(entry, "fr", primary_lang_code="el") == ""

    def test_legacy_single_language_row_without_translations_dict(self):
        legacy = {"original": "Hello", "translated": "Γεια σου"}
        assert get_entry_translation(legacy) == "Γεια σου"
        assert get_entry_translation(legacy, "el", primary_lang_code="el") == "Γεια σου"
        assert get_entry_translation(legacy, "fr", primary_lang_code="el") == ""
        # Without primary_lang_code, legacy single-language callers keep working
        assert get_entry_translation(legacy, "el") == "Γεια σου"


# ---------------------------------------------------------------------------
# 1. Direct SRT reconstruction via subtitle_io.reconstruct_subtitle / srt_parser
# ---------------------------------------------------------------------------


class TestDirectSrtReconstruction:
    def test_reconstruct_subtitle_srt_honors_target_lang_code(self):
        parsed = [
            {
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:03,000",
                "original": "Hello world",
                "translated": "Γεια σου κόσμε",
                "translations": {"el": "Γεια σου κόσμε", "fr": "Bonjour le monde"},
            },
            {
                "id": "2",
                "timecode": "00:00:04,000 --> 00:00:06,000",
                "original": "Goodbye",
                "translated": "Αντίο",
                "translations": {"el": "Αντίο"},
            },
        ]

        out = subtitle_io.reconstruct_subtitle(parsed, fmt="srt", target_lang_code="fr")
        assert "Bonjour le monde" in out
        assert "Γεια σου κόσμε" not in out
        assert "Αντίο" not in out
        assert "Goodbye" not in out

    def test_reconstruct_srt_preserves_pure_source_and_legacy_rows(self):
        pure_source = [
            {
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:02,000",
                "original": "Original line",
                "translated": "",
                "is_edited": False,
                "needs_review": False,
            }
        ]
        assert "Original line" in reconstruct_srt(pure_source)

        legacy_translated = [
            {
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:02,000",
                "original": "Hello",
                "translated": "Γεια σου",
            }
        ]
        assert "Γεια σου" in subtitle_io.reconstruct_subtitle(legacy_translated, fmt="srt")
        assert "Γεια σου" in subtitle_io.reconstruct_subtitle(
            legacy_translated, fmt="srt", target_lang_code="el", primary_lang_code="el"
        )
        assert "Γεια σου" not in subtitle_io.reconstruct_subtitle(
            legacy_translated, fmt="srt", target_lang_code="fr", primary_lang_code="el"
        )


# ---------------------------------------------------------------------------
# 2. source_clean.reconstruct_cleaned_srt (mapped and _rows_from_cleaned paths)
# ---------------------------------------------------------------------------


class TestReconstructCleanedSrtSecondaryLang:
    @pytest.fixture
    def project_env(self, tmp_path, monkeypatch):
        projects_dir = tmp_path / "projects"
        projects_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
        storage.create_project("Show", metadata={"target_language": "Greek"})
        raw_srt = (
            "1\n00:00:01,000 --> 00:00:03,000\nHello\n\n"
            "2\n00:00:04,000 --> 00:00:06,000\nSee you tomorrow\n"
        )
        storage.save_original_subtitle("Show", "S01E01", raw_srt, filename="S01E01.en.srt")
        return projects_dir

    def _cues(self):
        return [
            {
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:03,000",
                "original": "Hello",
                "translated": "Γεια σου",
                "translations": {"el": "Γεια σου", "fr": "Salut"},
            },
            {
                "id": "2",
                "timecode": "00:00:04,000 --> 00:00:06,000",
                "original": "See you tomorrow",
                "translated": "Τα λέμε αύριο",
                "translations": {"el": "Τα λέμε αύριο"},
            },
        ]

    def test_mapped_path_blanks_untranslated_secondary_cues(self, project_env):
        storage.save_episode_metadata("Show", "S01E01", {"clean_to_orig_map": {"0": [0], "1": [1]}})
        out = source_clean.reconstruct_cleaned_srt("Show", "S01E01", self._cues(), target_lang_code="fr")
        assert "Salut" in out
        assert "Γεια σου" not in out
        assert "Τα λέμε αύριο" not in out
        assert "See you tomorrow" not in out

    def test_unmapped_rows_from_cleaned_path_blanks_untranslated_secondary_cues(self, project_env):
        storage.save_episode_metadata("Show", "S01E01", {"structure_authoritative": True})
        out = source_clean.reconstruct_cleaned_srt("Show", "S01E01", self._cues(), target_lang_code="fr")
        assert "Salut" in out
        assert "Γεια σου" not in out
        assert "Τα λέμε αύριο" not in out
        assert "See you tomorrow" not in out

    def test_legacy_single_language_episode_exports_primary_normally(self, project_env):
        storage.save_episode_metadata("Show", "S01E01", {"clean_to_orig_map": {"0": [0], "1": [1]}})
        legacy_cues = [
            {
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:03,000",
                "original": "Hello",
                "translated": "Γεια σου",
            },
            {
                "id": "2",
                "timecode": "00:00:04,000 --> 00:00:06,000",
                "original": "See you tomorrow",
                "translated": "Τα λέμε αύριο",
            },
        ]
        out_el = source_clean.reconstruct_cleaned_srt("Show", "S01E01", legacy_cues, target_lang_code="el")
        assert "Γεια σου" in out_el
        assert "Τα λέμε αύριο" in out_el

        out_fr = source_clean.reconstruct_cleaned_srt("Show", "S01E01", legacy_cues, target_lang_code="fr")
        assert "Γεια σου" not in out_fr
        assert "Τα λέμε αύριο" not in out_fr


# ---------------------------------------------------------------------------
# 3. export_formatter._apply_output_conformance
# ---------------------------------------------------------------------------


class TestOutputConformanceSecondaryLang:
    def test_conformance_wraps_only_existing_secondary_text_and_never_writes_primary(self):
        long_fr = (
            "Ceci est une très longue phrase française qui dépasse largement "
            "la limite standard de quarante-deux caractères par ligne."
        )
        rows = [
            {
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:05,000",
                "original": "This is a very long English line.",
                "translated": "Αυτή είναι μια ελληνική γραμμή.",
                "translations": {"el": "Αυτή είναι μια ελληνική γραμμή.", "fr": long_fr},
            },
            {
                "id": "2",
                "timecode": "00:00:06,000 --> 00:00:09,000",
                "original": "Untranslated in French.",
                "translated": "Αμετάφραστο στα γαλλικά.",
                "translations": {"el": "Αμετάφραστο στα γαλλικά."},
            },
        ]

        _apply_output_conformance(
            rows,
            "fr",
            {"max_chars_per_line": 42, "max_lines": 2},
            primary_lang_code="el",
        )

        # Cue 1: French wrapped onto multiple lines
        assert "\n" in rows[0]["translations"]["fr"]
        assert "Αυτή" not in rows[0]["translations"]["fr"]
        # Cue 2: Greek was NEVER written into translations["fr"]
        assert "fr" not in rows[1]["translations"]
        assert rows[1]["translated"] == ""
        assert rows[1]["translations"]["el"] == "Αμετάφραστο στα γαλλικά."


# ---------------------------------------------------------------------------
# 4. SRT sibling detection and plain SRT companion export
# ---------------------------------------------------------------------------


class TestSrtSiblingAndPlainCompanion:
    @pytest.fixture
    def dual_env(self, tmp_path, monkeypatch):
        projects_dir = tmp_path / "projects"
        projects_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
        storage.create_project("Anime", metadata={"target_language": "Greek"})
        return tmp_path

    def test_has_translated_srt_sibling_ignores_primary_only_sibling_for_secondary(self, dual_env):
        # Sibling SRT episode translated only into Greek
        sibling_cues = [
            {
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:03,000",
                "original": "Hello",
                "translated": "Γεια σου",
                "translations": {"el": "Γεια σου"},
            }
        ]
        storage.save_episode("Anime", "S01E01 [srt]", sibling_cues, {})

        assert _has_translated_srt_sibling("Anime", "S01E01", "el") is True
        assert _has_translated_srt_sibling("Anime", "S01E01", "fr") is False

        # Legacy sibling without translations dict
        legacy_sibling = [
            {
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:03,000",
                "original": "Hello",
                "translated": "Γεια σου",
            }
        ]
        storage.save_episode("Anime", "S01E02 [srt]", legacy_sibling, {})
        assert _has_translated_srt_sibling("Anime", "S01E02", "el") is True
        assert _has_translated_srt_sibling("Anime", "S01E02", "fr") is False

        # Sibling with French translation -> True for French
        sibling_cues[0]["translations"]["fr"] = "Salut"
        storage.save_episode("Anime", "S01E01 [srt]", sibling_cues, {})
        assert _has_translated_srt_sibling("Anime", "S01E01", "fr") is True

    def test_ass_rows_to_srt_and_companion_never_leak_primary_and_preserve_caller_rows(self, dual_env):
        media = dual_env / "Show - S01E01.mkv"
        media.write_bytes(b"video")

        rows = [
            {
                "_ass": {"kind": "dialogue", "translatable": True},
                "timecode": "00:00:01,000 --> 00:00:03,000",
                "original": "Hello",
                "translated": "Γεια σου",
                "translations": {"el": "Γεια σου", "fr": "Bonjour"},
            },
            {
                "_ass": {"kind": "dialogue", "translatable": True},
                "timecode": "00:00:04,000 --> 00:00:06,000",
                "original": "Missing French",
                "translated": "Λείπει στα γαλλικά",
                "translations": {"el": "Λείπει στα γαλλικά"},
            },
        ]
        snapshot = copy.deepcopy(rows)

        srt_direct = _ass_rows_to_srt(rows, "fr", primary_lang_code="el")
        assert "Bonjour" in srt_direct
        assert "Γεια σου" not in srt_direct
        assert "Λείπει στα γαλλικά" not in srt_direct

        companion_path = _write_plain_srt_companion(
            rows,
            media,
            "fr",
            metadata={},
            project_name="Anime",
            episode_name="S01E01",
            protect=False,
            force=True,
            global_config={"max_chars_per_line": 42, "max_lines": 2},
            primary_lang_code="el",
        )
        assert companion_path is not None
        written = Path(companion_path).read_text(encoding="utf-8-sig")
        assert "Bonjour" in written
        assert "Γεια σου" not in written
        assert "Λείπει στα γαλλικά" not in written
        # Original editor rows must remain untouched
        assert rows == snapshot

    def test_auto_export_writes_french_srt_companion_when_srt_sibling_is_greek_only(self, dual_env):
        raw_ass = (
            "[Script Info]\nTitle: Test\nScriptType: v4.00+\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize\nStyle: Default, Arial, 20\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,Hello\n"
            "Dialogue: 0,0:00:04.00,0:00:06.00,Default,,0,0,0,,Untranslated\n"
        )
        storage.save_original_subtitle("Anime", "S01E01", raw_ass, filename="S01E01.ass")
        # Greek-only SRT sibling
        storage.save_episode(
            "Anime",
            "S01E01 [srt]",
            [
                {
                    "id": "1",
                    "timecode": "00:00:01,000 --> 00:00:03,000",
                    "original": "Hello",
                    "translated": "Γεια σου",
                    "translations": {"el": "Γεια σου"},
                }
            ],
            {},
        )
        media = dual_env / "Anime - S01E01.mkv"
        media.write_bytes(b"video")
        storage.save_global_config({"arr_path_mappings": [{"remote": "/media", "local": str(dual_env)}]})
        cues = [
            {
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:03,000",
                "original": "Hello",
                "translated": "Γεια σου",
                "translations": {"el": "Γεια σου", "fr": "Bonjour"},
                "_ass": {"index": 0, "kind": "dialogue", "translatable": True},
            },
            {
                "id": "2",
                "timecode": "00:00:04,000 --> 00:00:06,000",
                "original": "Untranslated",
                "translated": "Αμετάφραστο",
                "translations": {"el": "Αμετάφραστο"},
                "_ass": {"index": 1, "kind": "dialogue", "translatable": True},
            },
        ]
        snapshot = copy.deepcopy(cues)
        meta = {"arr_media_path": str(media)}
        storage.save_episode_metadata("Anime", "S01E01", meta)

        exported = auto_export_translated_subtitle("Anime", "S01E01", cues, meta, force=True, lang_code="fr")
        assert exported is not None
        companion = dual_env / "Anime - S01E01.fr.srt"
        assert companion.is_file()
        companion_text = companion.read_text(encoding="utf-8-sig")
        assert "Bonjour" in companion_text
        assert "Γεια σου" not in companion_text
        assert "Αμετάφραστο" not in companion_text
        assert cues == snapshot


# ---------------------------------------------------------------------------
# 5. alignment_audit and line_recovery secondary-language scoping
# ---------------------------------------------------------------------------


class TestAuditAndRecoverySecondaryLang:
    def test_alignment_audit_does_not_read_primary_text_for_secondary_language(self):
        row = {
            "original": "It happened in 1985",
            "translated": "Συνέβη το 1985",
            "translations": {"el": "Συνέβη το 1985"},
        }
        assert alignment_audit._translation_of(row, "fr") == ""
        assert alignment_audit._translation_of(row, "el") == "Συνέβη το 1985"

        # Shifted Greek translations must NOT trigger French alignment findings when French is absent
        rows = [
            {
                "original": "Year 1985 was cold",
                "translated": "Χρονιά 1990 ζεστή",
                "translations": {"el": "Χρονιά 1990 ζεστή"},
            },
            {
                "original": "Year 1990 was warm",
                "translated": "Χρονιά 2001 νέα",
                "translations": {"el": "Χρονιά 2001 νέα"},
            },
            {
                "original": "Year 2001 was new",
                "translated": "Χρονιά 2010 άλλη",
                "translations": {"el": "Χρονιά 2010 άλλη"},
            },
        ]
        assert alignment_audit.audit_alignment(rows, "el") != []
        assert alignment_audit.audit_alignment(rows, "fr") == []

        # Legacy single-language rows without translations dict still audit primary language
        legacy_rows = [
            {"original": "Year 1985 was cold", "translated": "Χρονιά 1990 ζεστή"},
            {"original": "Year 1990 was warm", "translated": "Χρονιά 2001 νέα"},
            {"original": "Year 2001 was new", "translated": "Χρονιά 2010 άλλη"},
        ]
        assert alignment_audit.audit_alignment(legacy_rows, "el", primary_lang_code="el") != []
        assert alignment_audit.audit_alignment(legacy_rows, "fr", primary_lang_code="el") == []

    @pytest.mark.asyncio
    async def test_retranslate_minority_lines_prompt_excludes_primary_text_for_secondary(self, tmp_path, monkeypatch):
        projects_dir = tmp_path / "projects"
        projects_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
        storage.create_project("Show", metadata={"target_language": "Greek"})

        parsed = [
            {
                "id": "1",
                "original": "The Guild awaits.",
                "translated": "Η Συντεχνία περιμένει.",
                "translations": {"el": "Η Συντεχνία περιμένει."},
            }
        ]
        drift = [
            {
                "term": "Guild",
                "canonical": "Guilde",
                "minority_lines": [{"index": 0}],
            }
        ]

        captured_prompts = []

        async def fake_generate(**kwargs):
            captured_prompts.append(kwargs["prompt"])
            return "1| La Guilde attend."

        with patch("adk_agents.llm_factory.generate", side_effect=fake_generate):
            count = await _retranslate_minority_lines(
                project_name="Show",
                parsed_srt=parsed,
                drift_findings=drift,
                target_lang_code="fr",
                target_lang_name="French",
                job_id="job-1",
                rate_limiter=None,
            )

        assert count == 1
        assert len(captured_prompts) == 1
        assert "Η Συντεχνία περιμένει." not in captured_prompts[0]
        assert parsed[0]["translations"]["fr"] == "La Guilde attend."
        assert parsed[0]["translated"] == "Η Συντεχνία περιμένει."

    @pytest.mark.asyncio
    async def test_translate_missing_line_with_context_excludes_primary_text_for_secondary(self, tmp_path, monkeypatch):
        projects_dir = tmp_path / "projects"
        projects_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
        storage.create_project("Show", metadata={"target_language": "Greek"})

        parsed = [
            {
                "id": "1",
                "original": "Line one",
                "translated": "Γραμμή ένα",
                "translations": {"el": "Γραμμή ένα"},
            },
            {
                "id": "2",
                "original": "Line two",
                "translated": "Γραμμή δύο",
                "translations": {"el": "Γραμμή δύο"},
            },
            {
                "id": "3",
                "original": "Line three",
                "translated": "Γραμμή τρία",
                "translations": {"el": "Γραμμή τρία", "fr": "Ligne trois"},
            },
        ]

        captured_prompts = []

        async def fake_generate(**kwargs):
            captured_prompts.append(kwargs["prompt"])
            return "Ligne deux"

        with patch("adk_agents.llm_factory.generate", side_effect=fake_generate):
            res = await _translate_missing_line_with_context(
                project_name="Show",
                episode_name="S01E01",
                line_idx=1,
                parsed_srt=parsed,
                translated_map={},
                target_lang_name="French",
                target_lang_code="fr",
                model_name="gemini-2.5-flash",
                rate_limiter=None,
            )

        assert res == "Ligne deux"
        assert len(captured_prompts) == 1
        assert "Γραμμή ένα" not in captured_prompts[0]
        assert "Γραμμή τρία" not in captured_prompts[0]
        assert "Ligne trois" in captured_prompts[0]


# ---------------------------------------------------------------------------
# 6. set_entry_translation shared write helper
# ---------------------------------------------------------------------------


class TestSetEntryTranslation:
    def test_secondary_write_isolates_primary_and_normalizes_non_dict_translations(self):
        for bad_translations in (None, "invalid", ["not", "a", "dict"]):
            entry = {
                "original": "Hello",
                "translated": "Γεια σου",
                "translations": bad_translations,
            }
            set_entry_translation(entry, "Hola", target_lang_code="es", primary_lang_code="el")
            assert entry["translations"] == {"es": "Hola"}
            assert entry["translated"] == "Γεια σου"

    def test_primary_and_legacy_writes_update_translated_field(self):
        primary_entry = {"original": "Hello", "translated": "Παλιό", "translations": None}
        set_entry_translation(primary_entry, "Γεια σου", target_lang_code="el", primary_lang_code="el")
        assert primary_entry["translations"] == {"el": "Γεια σου"}
        assert primary_entry["translated"] == "Γεια σου"

        legacy_entry = {"original": "Hello", "translated": "Παλιό"}
        set_entry_translation(legacy_entry, "Γεια σου", target_lang_code="el")
        assert legacy_entry["translations"] == {"el": "Γεια σου"}
        assert legacy_entry["translated"] == "Γεια σου"

        unscoped_entry = {"original": "Hello", "translated": "Παλιό"}
        set_entry_translation(unscoped_entry, "Γεια σου")
        assert unscoped_entry["translated"] == "Γεια σου"
        assert "translations" not in unscoped_entry

    def test_non_dict_entry_is_noop(self):
        set_entry_translation(None, "Hola", target_lang_code="es", primary_lang_code="el")


# ---------------------------------------------------------------------------
# 7. qc_funnel secondary-language isolation and translations=None safety
# ---------------------------------------------------------------------------


class TestQcFunnelSecondaryLang:
    def test_validate_lines_and_build_repair_prompt_never_leak_primary_text(self):
        from utils.qc_funnel import build_repair_prompt, validate_lines

        rows = [
            {
                "id": "1",
                "original": "Year 1985 was cold.",
                "translated": "Χρονιά 1990 ζεστή.",
                "translations": {"el": "Χρονιά 1990 ζεστή."},
            },
            {
                "id": "2",
                "original": "Year 1990 was warm.",
                "translated": "Χρονιά 2001 νέα.",
                "translations": None,
            },
            {
                "id": "3",
                "original": "Year 2001 was new.",
                "translated": "Χρονιά 2010 άλλη.",
            },
        ]

        # Greek primary text must NOT trigger wrong-script or alignment tickets for French
        assert validate_lines(rows, "fr", primary_code="el") == []
        # Primary Greek still gets alignment tickets
        assert validate_lines(rows, "el", primary_code="el") != []

        # build_repair_prompt must never leak primary Greek into CURRENT: for missing French
        prompt = build_repair_prompt(
            rows,
            [{"index": 0, "issues": ["test"]}, {"index": 1, "issues": ["test"]}, {"index": 2, "issues": ["test"]}],
            target_lang_code="fr",
            target_lang_name="French",
            primary_code="el",
        )
        assert "Χρονιά 1990 ζεστή." not in prompt
        assert "Χρονιά 2001 νέα." not in prompt
        assert "Χρονιά 2010 άλλη." not in prompt

        # Legacy single-language caller without primary_code still works
        legacy_rows = [{"original": "<i>Hello world</i>", "translated": "Γεια σου κόσμε"}]
        legacy_tickets = validate_lines(legacy_rows, "el")
        assert len(legacy_tickets) == 1
        legacy_prompt = build_repair_prompt(legacy_rows, legacy_tickets, "el", "Greek")
        assert "CURRENT: Γεια σου κόσμε" in legacy_prompt

    @pytest.mark.asyncio
    async def test_run_repair_pass_handles_none_translations_and_isolates_primary(self):
        from utils.qc_funnel import run_repair_pass

        rows = [
            {
                "id": "1",
                "original": "Hello world",
                "translated": "Γεια σου κόσμε",
                "translations": None,
            }
        ]
        tickets = [{"index": 0, "issues": ["test issue"]}]
        captured_prompts = []

        async def fake_generate(**kwargs):
            captured_prompts.append(kwargs["prompt"])
            return "1| Bonjour le monde"

        with patch("adk_agents.llm_factory.generate", side_effect=fake_generate):
            fixed = await run_repair_pass(
                rows,
                tickets,
                target_lang_code="fr",
                target_lang_name="French",
                primary_code="el",
                model_name="gemini-2.5-flash",
                rate_limiter=None,
            )

        assert fixed == 1
        assert len(captured_prompts) == 1
        assert "Γεια σου κόσμε" not in captured_prompts[0]
        assert rows[0]["translations"] == {"fr": "Bonjour le monde"}
        assert rows[0]["translated"] == "Γεια σου κόσμε"


# ---------------------------------------------------------------------------
# 8. review_pipeline secondary-language isolation and translations=None safety
# ---------------------------------------------------------------------------


class TestReviewPipelineSecondaryLang:
    @pytest.mark.asyncio
    async def test_select_and_run_review_skip_untranslated_secondary_rows(self, monkeypatch):
        from utils.review_pipeline import run_review, select_lines_for_review

        glossary = {"terms": [{"term": "Alice", "type": "person"}]}
        rows = [
            {
                "id": "1",
                "original": "Alice, where are you going?",
                "translated": "Αλίκη, πού πηγαίνεις τόσο γρήγορα σήμερα το πρωί;",
                "translations": {"el": "Αλίκη, πού πηγαίνεις τόσο γρήγορα σήμερα το πρωί;"},
            },
            {
                "id": "2",
                "original": "Alice is here!",
                "translated": "Η Αλίκη είναι εδώ!",
                "translations": None,
            },
        ]

        # Primary Greek selects both rows, secondary French selects none
        assert select_lines_for_review(rows, glossary, target_lang_code="el", primary_code="el") != []
        assert select_lines_for_review(rows, glossary, target_lang_code="fr", primary_code="el") == []

        # run_review skips untranslated secondary rows without invoking the reviewer LLM
        def fail_if_called(**kwargs):
            raise AssertionError("Reviewer agent should not be called when no secondary translations exist")

        monkeypatch.setattr("adk_agents.reviewer_agent.create_reviewer_agent", fail_if_called)
        res = await run_review(
            rows,
            [0, 1],
            glossary,
            target_language="French",
            target_lang_code="fr",
            primary_code="el",
        )
        assert res == []

        # Legacy single-language caller without primary_code still selects lines
        legacy = [{"original": "Alice is here!", "translated": "Η Αλίκη είναι εδώ!"}]
        assert select_lines_for_review(legacy, glossary, target_lang_code="el") == [0]

    def test_apply_review_results_handles_none_translations_and_never_leaks_bad_target(self):
        from utils.review_pipeline import ReviewResult, apply_review_results

        rows = [
            {
                "id": "1",
                "original": "Good morning",
                "translated": "Καλημέρα",
                "translations": None,
            }
        ]
        recorded = []

        with patch("utils.review_feedback.record_feedback_batch", side_effect=recorded.extend):
            stats = apply_review_results(
                rows,
                [
                    ReviewResult(
                        line_index=0,
                        scores={"accuracy": 0.4},
                        avg_score=0.4,
                        issues="missing translation",
                        suggestion="Bonjour",
                        needs_retranslation=True,
                    )
                ],
                project="Show",
                episode="S01E01",
                lang_code="fr",
                primary_code="el",
            )

        assert stats["retranslated"] == 1
        assert rows[0]["translations"] == {"fr": "Bonjour"}
        assert rows[0]["translated"] == "Καλημέρα"
        assert len(recorded) == 1
        assert recorded[0]["bad_target"] == ""


# ---------------------------------------------------------------------------
# 9. subtitle_conformance secondary-language isolation and translations=None
# ---------------------------------------------------------------------------


class TestSubtitleConformanceSecondaryLang:
    def test_conformance_passes_ignore_missing_secondary_and_handle_none_translations(self):
        from utils.subtitle_conformance import (
            _set_row_text,
            apply_wrapping,
            autobalance_rows,
            default_limits,
            flag_violations,
            measure,
        )

        long_greek = (
            "Αυτή είναι μια εξαιρετικά μεγάλη ελληνική πρόταση που ξεπερνάει "
            "κατά πολύ το επιτρεπτό όριο χαρακτήρων ανά γραμμή."
        )
        rows = [
            {
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:02,000",
                "original": "Very long English subtitle line for conformance testing.",
                "translated": long_greek,
                "translations": {"el": long_greek},
            },
            {
                "id": "2",
                "timecode": "00:00:03,000 --> 00:00:04,000",
                "original": "Another long English subtitle line for conformance testing.",
                "translated": long_greek,
                "translations": None,
            },
            {
                "id": "3",
                "timecode": "00:00:05,000 --> 00:00:06,000",
                "original": "Legacy single-language row without translations map.",
                "translated": long_greek,
            },
        ]
        limits = default_limits({"max_chars_per_line": 42, "max_lines": 2, "max_cps": 17.0})

        assert measure(rows, limits, target_lang_code="fr", primary_code="el")["count"] == 0
        assert flag_violations(rows, limits, target_lang_code="fr", primary_code="el") == 0
        assert autobalance_rows(rows, limits, target_lang_code="fr", primary_code="el") == 0
        assert apply_wrapping(rows, limits, target_lang_code="fr", primary_code="el") == 0

        # Primary Greek text was never copied into French slots or flagged
        assert "fr" not in rows[0]["translations"]
        assert rows[1]["translations"] is None
        assert "translations" not in rows[2]
        assert not rows[0].get("needs_review")
        assert not rows[1].get("needs_review")
        assert not rows[2].get("needs_review")

        # Writing to a row with translations=None succeeds without TypeError
        _set_row_text(rows[1], "Bonjour le monde", target_lang_code="fr", primary_code="el")
        assert rows[1]["translations"] == {"fr": "Bonjour le monde"}
        assert rows[1]["translated"] == long_greek

        # Legacy single-language row without primary_code still wraps normally
        legacy_rows = [{"timecode": "00:00:01,000 --> 00:00:04,000", "translated": long_greek}]
        assert apply_wrapping(legacy_rows, limits) == 1
        assert "\n" in legacy_rows[0]["translated"]


# ---------------------------------------------------------------------------
# 10. batch_ops._process_retranslation_for_comparison primary isolation
# ---------------------------------------------------------------------------


class TestComparisonRetranslationSecondaryLang:
    @pytest.mark.asyncio
    async def test_secondary_comparison_preserves_primary_and_handles_none_maps(self, tmp_path, monkeypatch):
        from services.translation import batch_ops

        projects_dir = tmp_path / "projects"
        projects_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
        storage.create_project("Show", metadata={"target_language": "Greek"})

        initial_rows = [
            {
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:03,000",
                "original": "Hello world",
                "translated": "Γεια σου κόσμε",
                "previous_translated": "Παλιό ελληνικό",
                "translations": {"el": "Γεια σου κόσμε"},
                "comparisons": None,
            },
            {
                "id": "2",
                "timecode": "00:00:04,000 --> 00:00:06,000",
                "original": "Goodbye",
                "translated": "Αντίο",
                "translations": None,
            },
        ]
        storage.save_episode("Show", "S01E01", initial_rows, {})

        class _FakeRunner:
            def __init__(self, **kwargs):
                pass

            async def run_async(self, **kwargs):
                class _Part:
                    text = '[{"index": 1, "text": "Hola mundo"}, {"index": 2, "text": "Adiós"}]'

                class _Content:
                    parts = [_Part()]

                class _Event:
                    content = _Content()

                yield _Event()

        async def _fake_generate(**kwargs):
            out = ""
            async for event in _FakeRunner().run_async():
                for part in event.content.parts:
                    out += part.text
            return out

        monkeypatch.setattr("adk_agents.llm_factory.generate", _fake_generate)
        monkeypatch.setattr(
            storage,
            "load_global_config",
            lambda: {"context_cache_enabled": False, "tm_enabled": False, "character_profiles_enabled": False},
        )
        monkeypatch.setattr(batch_ops, "auto_export_translated_subtitle", lambda *a, **kw: None)
        monkeypatch.setattr("services.translation.batch_runner.update_job", lambda *a, **kw: None)

        await batch_ops._process_retranslation_for_comparison(
            job_id="job-es",
            project_name="Show",
            episode_name="S01E01",
            target_lang="Spanish",
            model_name="gemini-2.5-flash",
            comparison_key="comp_es",
        )

        saved = storage.load_episode("Show", "S01E01")["data"]
        assert saved[0]["comparisons"]["comp_es"] == "Hola mundo"
        assert saved[0]["translations"]["es"] == "Hola mundo"
        assert saved[0]["translations"]["el"] == "Γεια σου κόσμε"
        assert saved[0]["translated"] == "Γεια σου κόσμε"
        assert saved[0]["previous_translated"] == "Παλιό ελληνικό"

        assert saved[1]["comparisons"]["comp_es"] == "Adiós"
        assert saved[1]["translations"] == {"es": "Adiós"}
        assert saved[1]["translated"] == "Αντίο"
        assert "previous_translated" not in saved[1]

    @pytest.mark.asyncio
    async def test_primary_comparison_updates_translated_and_previous_translated(self, tmp_path, monkeypatch):
        from services.translation import batch_ops

        projects_dir = tmp_path / "projects"
        projects_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
        storage.create_project("Show", metadata={"target_language": "Greek"})

        initial_rows = [
            {
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:03,000",
                "original": "Hello world",
                "translated": "Παλιό ελληνικό",
                "translations": None,
                "comparisons": None,
            }
        ]
        storage.save_episode("Show", "S01E01", initial_rows, {})

        class _FakeRunner:
            def __init__(self, **kwargs):
                pass

            async def run_async(self, **kwargs):
                class _Part:
                    text = '[{"index": 1, "text": "Νέο ελληνικό"}]'

                class _Content:
                    parts = [_Part()]

                class _Event:
                    content = _Content()

                yield _Event()

        async def _fake_generate(**kwargs):
            out = ""
            async for event in _FakeRunner().run_async():
                for part in event.content.parts:
                    out += part.text
            return out

        monkeypatch.setattr("adk_agents.llm_factory.generate", _fake_generate)
        monkeypatch.setattr(
            storage,
            "load_global_config",
            lambda: {"context_cache_enabled": False, "tm_enabled": False, "character_profiles_enabled": False},
        )
        monkeypatch.setattr(batch_ops, "auto_export_translated_subtitle", lambda *a, **kw: None)
        monkeypatch.setattr("services.translation.batch_runner.update_job", lambda *a, **kw: None)

        await batch_ops._process_retranslation_for_comparison(
            job_id="job-el",
            project_name="Show",
            episode_name="S01E01",
            target_lang="Greek",
            model_name="gemini-2.5-flash",
            comparison_key="comp_el",
        )

        saved = storage.load_episode("Show", "S01E01")["data"]
        assert saved[0]["comparisons"]["comp_el"] == "Νέο ελληνικό"
        assert saved[0]["translations"]["el"] == "Νέο ελληνικό"
        assert saved[0]["translated"] == "Νέο ελληνικό"
        assert saved[0]["previous_translated"] == "Παλιό ελληνικό"


# ---------------------------------------------------------------------------
# 11. ASS reconstruction language scoping across all branches and wrappers
# ---------------------------------------------------------------------------


class TestAssReconstructionSecondaryLang:
    SAMPLE_ASS = (
        "[Script Info]\n"
        "Title: Test\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1920\n"
        "PlayResY: 1080\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n"
        "Style: Sign,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{\\i1}Hello world{\\i0}\n"
        "Dialogue: 0,0:00:04.00,0:00:06.00,Default,,0,0,0,,Goodbye world\n"
        "Dialogue: 0,0:00:07.00,0:00:09.00,Sign,,0,0,0,,{\\pos(960,120)}CHAPTER 1\n"
    )

    def _indexed_entries(self):
        from utils.ass_parser import parse_ass

        entries = parse_ass(self.SAMPLE_ASS)
        entries[0]["translated"] = "Γεια σου κόσμε"
        entries[0]["translations"] = {"el": "Γεια σου κόσμε", "es": "Hola mundo"}
        entries[1]["translated"] = "Αντίο κόσμε"
        entries[1]["translations"] = {"el": "Αντίο κόσμε"}
        entries[2]["translated"] = "ΚΕΦΑΛΑΙΟ 1"
        entries[2]["translations"] = {"el": "ΚΕΦΑΛΑΙΟ 1"}
        return entries

    def test_reconstruct_subtitle_ass_scopes_secondary_language_and_preserves_authored_events(self):
        entries = self._indexed_entries()

        out = subtitle_io.reconstruct_subtitle(
            entries,
            fmt="ass",
            original_content=self.SAMPLE_ASS,
            target_lang_code="es",
            primary_lang_code="el",
        )

        assert "{\\i1}Hola mundo{\\i0}" in out
        assert "Γεια σου κόσμε" not in out
        assert "Αντίο κόσμε" not in out
        assert "ΚΕΦΑΛΑΙΟ 1" not in out
        # Untranslated cue and sign keep their authored ASS text rather than leaking primary Greek
        assert "Goodbye world" in out
        assert "{\\pos(960,120)}CHAPTER 1" in out

    def test_reconstruct_ass_indexed_all_untranslated_secondary_does_not_leak_primary(self):
        from utils.ass_parser import parse_ass, reconstruct_ass

        entries = parse_ass(self.SAMPLE_ASS)
        entries[0]["translated"] = "Γεια σου κόσμε"
        entries[0]["translations"] = {"el": "Γεια σου κόσμε"}
        entries[1]["translated"] = "Αντίο κόσμε"
        entries[1]["translations"] = {"el": "Αντίο κόσμε"}

        out = reconstruct_ass(
            entries,
            original_content=self.SAMPLE_ASS,
            target_lang_code="es",
            primary_lang_code="el",
        )

        assert "Γεια σου κόσμε" not in out
        assert "Αντίο κόσμε" not in out
        assert "{\\i1}Hello world{\\i0}" in out
        assert "Goodbye world" in out

    def test_reconstruct_ass_indexless_slots_never_leak_primary(self):
        from utils.ass_parser import reconstruct_ass

        plain_rows = [
            {
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:03,000",
                "original": "Hello world",
                "translated": "Γεια σου κόσμε",
                "translations": {"el": "Γεια σου κόσμε", "es": "Hola mundo"},
            },
            {
                "id": "2",
                "timecode": "00:00:04,000 --> 00:00:06,000",
                "original": "Goodbye world",
                "translated": "Αντίο κόσμε",
                "translations": {"el": "Αντίο κόσμε"},
            },
            {
                "id": "3",
                "timecode": "00:00:07,000 --> 00:00:09,000",
                "original": "CHAPTER 1",
                "translated": "ΚΕΦΑΛΑΙΟ 1",
                "translations": {"el": "ΚΕΦΑΛΑΙΟ 1"},
            },
        ]

        out = reconstruct_ass(
            plain_rows,
            original_content=self.SAMPLE_ASS,
            target_lang_code="es",
            primary_lang_code="el",
        )

        assert "{\\i1}Hola mundo{\\i0}" in out
        assert "Γεια σου κόσμε" not in out
        assert "Αντίο κόσμε" not in out
        assert "ΚΕΦΑΛΑΙΟ 1" not in out
        assert "Goodbye world" in out
        assert "{\\pos(960,120)}CHAPTER 1" in out

    def test_reconstruct_ass_orphan_entries_never_leak_primary(self):
        from utils.ass_parser import reconstruct_ass

        comment_only_ass = (
            "[Script Info]\nTitle: Comments Only\nScriptType: v4.00+\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize\nStyle: Default,Arial,20\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Comment: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,Note\n"
        )
        plain_rows = [
            {
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:03,000",
                "original": "Hello world",
                "translated": "Γεια σου κόσμε",
                "translations": {"el": "Γεια σου κόσμε", "es": "Hola mundo"},
            },
            {
                "id": "2",
                "timecode": "00:00:04,000 --> 00:00:06,000",
                "original": "Goodbye world",
                "translated": "Αντίο κόσμε",
                "translations": {"el": "Αντίο κόσμε"},
            },
        ]

        out = reconstruct_ass(
            plain_rows,
            original_content=comment_only_ass,
            target_lang_code="es",
            primary_lang_code="el",
        )

        assert "Hola mundo" in out
        assert "Γεια σου κόσμε" not in out
        assert "Αντίο κόσμε" not in out
        assert "Goodbye world" in out

    def test_reconstruct_ass_no_original_fallback_never_leaks_primary(self):
        from utils.ass_parser import reconstruct_ass

        entries = [
            {
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:03,000",
                "original": "Hello world",
                "translated": "Γεια σου κόσμε",
                "translations": {"el": "Γεια σου κόσμε", "es": "Hola mundo"},
                "_ass": {
                    "kind": "dialogue",
                    "translatable": True,
                    "style": "Default",
                    "start_ms": 1000,
                    "end_ms": 3000,
                    "raw_text": "Hello world",
                },
            },
            {
                "id": "2",
                "timecode": "00:00:04,000 --> 00:00:06,000",
                "original": "Goodbye world",
                "translated": "Αντίο κόσμε",
                "translations": {"el": "Αντίο κόσμε"},
                "_ass": {
                    "kind": "dialogue",
                    "translatable": True,
                    "style": "Default",
                    "start_ms": 4000,
                    "end_ms": 6000,
                    "raw_text": "{\\pos(100,100)}Goodbye world",
                },
            },
            {
                "id": "3",
                "timecode": "00:00:07,000 --> 00:00:09,000",
                "original": "No raw text cue",
                "translated": "Χωρίς raw text",
                "translations": {"el": "Χωρίς raw text"},
                "_ass": {
                    "kind": "dialogue",
                    "translatable": True,
                    "style": "Default",
                    "start_ms": 7000,
                    "end_ms": 9000,
                },
            },
        ]

        out = reconstruct_ass(
            entries,
            original_content=None,
            target_lang_code="es",
            primary_lang_code="el",
        )

        assert "Hola mundo" in out
        assert "Γεια σου κόσμε" not in out
        assert "Αντίο κόσμε" not in out
        assert "Χωρίς raw text" not in out
        assert "{\\pos(100,100)}Goodbye world" in out

    def test_reconstruct_ass_primary_language_fallback_and_legacy_rows(self):
        from utils.ass_parser import parse_ass, reconstruct_ass

        # Primary language falls back to entry["translated"] when translations[primary] is absent
        entries = parse_ass(self.SAMPLE_ASS)
        entries[0]["translated"] = "Γεια σου κόσμε"
        entries[0]["translations"] = {}
        entries[1]["translated"] = "Αντίο κόσμε"
        entries[1]["translations"] = {"el": "Αντίο κόσμε"}

        out_primary = reconstruct_ass(
            entries,
            original_content=self.SAMPLE_ASS,
            target_lang_code="el",
            primary_lang_code="el",
        )
        assert "{\\i1}Γεια σου κόσμε{\\i0}" in out_primary
        assert "Αντίο κόσμε" in out_primary

        # Legacy single-language rows without translations dict
        legacy_entries = parse_ass(self.SAMPLE_ASS)
        legacy_entries[0]["translated"] = "Γεια σου κόσμε"
        legacy_entries[1]["translated"] = "Αντίο κόσμε"

        # Without target_lang_code: legacy callers keep working
        out_unscoped = reconstruct_ass(legacy_entries, original_content=self.SAMPLE_ASS)
        assert "{\\i1}Γεια σου κόσμε{\\i0}" in out_unscoped
        assert "Αντίο κόσμε" in out_unscoped

        # With primary_lang_code matching target_lang_code: emits legacy primary
        out_legacy_el = reconstruct_ass(
            legacy_entries,
            original_content=self.SAMPLE_ASS,
            target_lang_code="el",
            primary_lang_code="el",
        )
        assert "{\\i1}Γεια σου κόσμε{\\i0}" in out_legacy_el
        assert "Αντίο κόσμε" in out_legacy_el

        # With secondary target_lang_code != primary_lang_code: never leaks legacy primary
        out_legacy_es = reconstruct_ass(
            legacy_entries,
            original_content=self.SAMPLE_ASS,
            target_lang_code="es",
            primary_lang_code="el",
        )
        assert "Γεια σου κόσμε" not in out_legacy_es
        assert "Αντίο κόσμε" not in out_legacy_es
        assert "{\\i1}Hello world{\\i0}" in out_legacy_es

    def test_source_clean_export_ass_forwards_primary_lang_code(self):
        from utils.ass_parser import parse_ass

        # Legacy entries without translations dict: primary_lang_code="el" must block "es" fallback
        legacy_entries = parse_ass(self.SAMPLE_ASS)
        legacy_entries[0]["translated"] = "Γεια σου κόσμε"
        legacy_entries[1]["translated"] = "Αντίο κόσμε"

        out_without_deleted = source_clean.export_ass(
            legacy_entries,
            original_content=self.SAMPLE_ASS,
            target_lang="es",
            primary_lang_code="el",
        )
        assert "Γεια σου κόσμε" not in out_without_deleted
        assert "Αντίο κόσμε" not in out_without_deleted

        out_with_deleted = source_clean.export_ass(
            legacy_entries,
            original_content=self.SAMPLE_ASS,
            target_lang="es",
            deleted_event_indices={2},
            primary_lang_code="el",
        )
        assert "Γεια σου κόσμε" not in out_with_deleted
        assert "Αντίο κόσμε" not in out_with_deleted
        assert "CHAPTER 1" not in out_with_deleted


