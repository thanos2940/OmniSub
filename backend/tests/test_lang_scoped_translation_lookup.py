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
from utils.translation_lookup import get_entry_translation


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
