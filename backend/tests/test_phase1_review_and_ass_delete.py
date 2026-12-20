"""
TDD Tests for Phase 1: Review Queue TM Recording, Debounced NAS Export, and ASS deleted=True Cue Skipping.
Covers F-05 and F-19.
"""

import asyncio
from unittest.mock import MagicMock
import pytest

from routers import review
from routers.review import (
    resolve_review_item,
    resolve_all_review_items,
    save_review_line,
    _export_tasks,
)
from utils import storage
from utils.ass_parser import parse_ass, reconstruct_ass, export_ass


@pytest.fixture(autouse=True)
def cleanup_export_tasks():
    """Cancel and clear any pending export tasks after each test."""
    yield
    for task in list(_export_tasks.values()):
        if not task.done():
            task.cancel()
    _export_tasks.clear()


# ============================================================================
# F-05: Review Queue TM Recording & Immediate/Debounced Export
# ============================================================================

@pytest.mark.asyncio
async def test_resolve_review_item_records_tm_when_text_changed(monkeypatch):
    """Verify resolve_review_item records user edits to TM when translated_text changes."""
    project_name = "test_proj"
    episode_name = "S01E01"

    lines = [
        {
            "index": 0,
            "original": "Good morning",
            "translated": "Καλημέρα παλιό",
            "translations": {"el": "Καλημέρα παλιό"},
            "needs_review": True,
            "review_issues": "low confidence",
        }
    ]
    saved_data = []

    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": lines})
    monkeypatch.setattr(storage, "load_project_metadata", lambda p: {"target_language": "Greek"})
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode", lambda p, e, d, m: saved_data.append((d, m)))

    mock_record_user_edits = MagicMock()
    monkeypatch.setattr("services.translation.helpers._record_user_edits", mock_record_user_edits)

    mock_auto_export = MagicMock(return_value="/media/test.el.srt")
    monkeypatch.setattr("services.translation.export_formatter.auto_export_translated_subtitle", mock_auto_export)

    res = await resolve_review_item(
        project_name=project_name,
        episode_name=episode_name,
        line_index=0,
        translated_text="Καλημέρα καινούριο",
    )

    assert res["status"] == "resolved"
    assert res["all_resolved"] is True
    assert res["delivered"] is True
    assert res["output_path"] == "/media/test.el.srt"

    # TM was updated
    assert mock_record_user_edits.called
    call_args = mock_record_user_edits.call_args
    assert call_args[0][0] == project_name
    assert call_args[0][1] == episode_name
    assert call_args[0][2][0]["translated"] == "Καλημέρα παλιό"
    assert call_args[0][3][0]["translated"] == "Καλημέρα καινούριο"
    assert call_args[1]["lang"] == "el"

    # line flags cleared
    assert "needs_review" not in lines[0]


@pytest.mark.asyncio
async def test_resolve_review_item_no_tm_when_text_unchanged(monkeypatch):
    """Verify resolve_review_item does NOT record TM when text is unchanged."""
    project_name = "test_proj"
    episode_name = "S01E01"

    lines = [
        {
            "index": 0,
            "original": "Good morning",
            "translated": "Καλημέρα",
            "translations": {"el": "Καλημέρα"},
            "needs_review": True,
        }
    ]

    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": lines})
    monkeypatch.setattr(storage, "load_project_metadata", lambda p: {"target_language": "Greek"})
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)

    mock_record_user_edits = MagicMock()
    monkeypatch.setattr("services.translation.helpers._record_user_edits", mock_record_user_edits)
    monkeypatch.setattr("services.translation.export_formatter.auto_export_translated_subtitle", lambda *a, **k: None)

    res = await resolve_review_item(
        project_name=project_name,
        episode_name=episode_name,
        line_index=0,
        translated_text="Καλημέρα",
    )

    assert res["status"] == "resolved"
    assert not mock_record_user_edits.called


@pytest.mark.asyncio
async def test_resolve_review_item_debounced_when_lines_remain(monkeypatch):
    """Verify debounced export is scheduled when lines still have needs_review=True."""
    project_name = "test_proj"
    episode_name = "S01E01"

    lines = [
        {"index": 0, "original": "Hi", "translated": "Γεια", "needs_review": True},
        {"index": 1, "original": "Bye", "translated": "Αντίο", "needs_review": True},
    ]

    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": lines})
    monkeypatch.setattr(storage, "load_project_metadata", lambda p: {"target_language": "Greek"})
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)

    mock_auto_export = MagicMock()
    monkeypatch.setattr("services.translation.export_formatter.auto_export_translated_subtitle", mock_auto_export)

    res = await resolve_review_item(
        project_name=project_name,
        episode_name=episode_name,
        line_index=0,
    )

    # All resolved is False because line 1 still needs review
    assert res["all_resolved"] is False
    assert res["delivered"] is False
    # Immediate auto_export should NOT be called
    assert not mock_auto_export.called
    # A debounced task is registered
    key = (project_name, episode_name)
    assert key in _export_tasks
    assert not _export_tasks[key].done()


@pytest.mark.asyncio
async def test_save_review_line_records_tm_and_schedules_debounce(monkeypatch):
    """Verify save_review_line records TM edit and schedules debounced export."""
    project_name = "test_proj"
    episode_name = "S01E01"

    lines = [
        {
            "index": 0,
            "original": "Good afternoon",
            "translated": "Παλιά μετάφραση",
            "translations": {"el": "Παλιά μετάφραση"},
            "needs_review": True,
        }
    ]

    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": lines})
    monkeypatch.setattr(storage, "load_project_metadata", lambda p: {"target_language": "Greek"})
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)

    mock_record_user_edits = MagicMock()
    monkeypatch.setattr("services.translation.helpers._record_user_edits", mock_record_user_edits)

    res = await save_review_line(
        project_name=project_name,
        episode_name=episode_name,
        line_index=0,
        translated_text="Νέα μετάφραση",
    )

    assert res["status"] == "saved"
    assert lines[0]["translated"] == "Νέα μετάφραση"
    assert lines[0]["translations"]["el"] == "Νέα μετάφραση"

    assert mock_record_user_edits.called
    key = (project_name, episode_name)
    assert key in _export_tasks


@pytest.mark.asyncio
async def test_resolve_all_review_items_clears_and_exports(monkeypatch):
    """Verify resolve_all_review_items uses metadata index, clears flags, and exports subtitles."""
    project_name = "test_proj"

    ep1_data = [{"index": 0, "original": "Line 1", "translated": "Γ1", "needs_review": True}]
    ep2_data = [{"index": 0, "original": "Line 2", "translated": "Γ2", "needs_review": True}]

    def fake_load_episode(p, e):
        if e == "ep1":
            return {"data": ep1_data}
        if e == "ep2":
            return {"data": ep2_data}
        return None

    monkeypatch.setattr(storage, "load_episode", fake_load_episode)
    monkeypatch.setattr(storage, "load_project_metadata", lambda p: {"target_language": "Greek"})
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)

    # Mock metadata index to return the two episodes with review
    mock_list_with_review = MagicMock(return_value=[("test_proj", "ep1"), ("test_proj", "ep2")])
    monkeypatch.setattr("utils.metadata_index.list_with_review", mock_list_with_review)

    mock_auto_export = MagicMock(side_effect=lambda p, e, *a, **k: f"/exports/{e}.srt")
    monkeypatch.setattr("services.translation.export_formatter.auto_export_translated_subtitle", mock_auto_export)

    res = await resolve_all_review_items(project_name=project_name)

    assert res["status"] == "resolved"
    assert res["count"] == 2
    assert "ep1" in res["delivered_episodes"]
    assert "ep2" in res["delivered_episodes"]

    assert "needs_review" not in ep1_data[0]
    assert "needs_review" not in ep2_data[0]
    assert mock_auto_export.call_count == 2


# ============================================================================
# F-19: ASS deleted=True Cue Skipping in reconstruct_ass / export_ass
# ============================================================================

SAMPLE_ASS = """[Script Info]
Title: Sample
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,50,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,20,20,20,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,First line
Dialogue: 0,0:00:04.00,0:00:06.00,Default,,0,0,0,,Second line to delete
Dialogue: 0,0:00:07.00,0:00:09.00,Default,,0,0,0,,Third line kept
"""


def test_reconstruct_ass_skips_deleted_cues_with_original_content():
    """Verify that cues with deleted=True are omitted from reconstructed ASS with original_content."""
    parsed = parse_ass(SAMPLE_ASS)
    assert len(parsed) == 3

    # Mark second line as deleted
    parsed[0]["translated"] = "Πρώτη γραμμή"
    parsed[1]["deleted"] = True
    parsed[2]["translated"] = "Τρίτη γραμμή"

    out = reconstruct_ass(parsed, original_content=SAMPLE_ASS, target_lang_code="el")

    assert "First line" not in out
    assert "Πρώτη γραμμή" in out
    assert "Second line to delete" not in out
    assert "Third line kept" not in out
    assert "Τρίτη γραμμή" in out


def test_reconstruct_ass_skips_deleted_cues_fallback_no_original():
    """Verify that cues with deleted=True are omitted in fallback (no original_content)."""
    parsed = [
        {"original": "Line 1", "translated": "Γραμμή 1", "timecode": "00:00:01,000 --> 00:00:02,000"},
        {"original": "Line 2", "translated": "Γραμμή 2", "deleted": True, "timecode": "00:00:03,000 --> 00:00:04,000"},
        {"original": "Line 3", "translated": "Γραμμή 3", "timecode": "00:00:05,000 --> 00:00:06,000"},
    ]

    out = reconstruct_ass(parsed, original_content=None, target_lang_code="el")

    assert "Γραμμή 1" in out
    assert "Γραμμή 2" not in out
    assert "Γραμμή 3" in out


def test_reconstruct_ass_sequential_fallback_skips_deleted():
    """Verify plain rows (no _ass metadata) in original_content skip deleted=True."""
    parsed = [
        {"original": "Line 1", "translated": "Γραμμή 1"},
        {"original": "Line 2", "translated": "Γραμμή 2", "deleted": True},
        {"original": "Line 3", "translated": "Γραμμή 3"},
    ]

    out = reconstruct_ass(parsed, original_content=SAMPLE_ASS, target_lang_code="el")

    assert "Γραμμή 1" in out
    assert "Second line to delete" not in out
    assert "Γραμμή 2" not in out
    assert "Γραμμή 3" in out


def test_export_ass_alias():
    """Verify export_ass is an alias for reconstruct_ass in ass_parser."""
    assert export_ass is reconstruct_ass


# ============================================================================
# Review Pipeline Hardening: Selector, Index Parsing, Validation, TM Feedback
# ============================================================================

def test_select_lines_for_review_clean_french_and_ass_greek():
    """Clean French lines and ASS-styled Greek lines must not be falsely selected."""
    from utils.review_pipeline import select_lines_for_review

    french_rows = [
        {
            "original": f"We arrived at the station on time number {i}.",
            "translated": f"Nous sommes arrivés à la gare numéro {i}.",
            "translations": {"fr": f"Nous sommes arrivés à la gare numéro {i}."},
        }
        for i in range(20)
    ]
    assert select_lines_for_review(french_rows, {"terms": []}, target_lang_code="fr") == []

    ass_greek_rows = [
        {
            "original": "{\\an8}Good morning,\\Nmy friend.",
            "translated": "{\\an8}{\\pos(320,100)}Καλημέρα,\\Nφίλε μου.",
            "translations": {"el": "{\\an8}{\\pos(320,100)}Καλημέρα,\\Nφίλε μου."},
        }
    ]
    assert select_lines_for_review(ass_greek_rows, {"terms": []}, target_lang_code="el") == []

    # Person terms must use word boundaries on visible source text (not substrings or tags)
    glossary = {"terms": [{"term": "Al", "translation": "Αλ", "type": "person"}]}
    boundary_rows = [
        {"original": "{\\fnArial}We also walked home.", "translated": "Περπατήσαμε επίσης σπίτι."},
        {"original": "<i>Al</i> is waiting outside.", "translated": "Ο Αλ περιμένει έξω."},
        {"original": "Nothing special happens here.", "translated": "Τίποτα ιδιαίτερο εδώ."},
        {"original": "Another calm neutral sentence.", "translated": "Άλλη μία ήρεμη πρόταση."},
    ]
    selected = select_lines_for_review(boundary_rows, glossary, target_lang_code="el")
    assert selected == [1]


def test_parse_review_response_drops_invalid_and_unrequested_indices():
    """Malformed or unrequested reviewer indices are dropped instead of targeting cue 0."""
    import json
    from utils.review_pipeline import _parse_review_response

    payload = json.dumps([
        {"scores": {"accuracy": 0.2}, "issues": "missing index", "suggestion": "Κακό"},
        {"index": 0, "scores": {"accuracy": 0.2}, "issues": "zero index", "suggestion": "Κακό"},
        {"index": -2, "scores": {"accuracy": 0.2}, "issues": "negative index", "suggestion": "Κακό"},
        {"index": True, "scores": {"accuracy": 0.2}, "issues": "bool index", "suggestion": "Κακό"},
        {"index": "2", "scores": {"accuracy": 0.2}, "issues": "string index", "suggestion": "Κακό"},
        {"index": 2.5, "scores": {"accuracy": 0.2}, "issues": "float index", "suggestion": "Κακό"},
        {"index": 5, "scores": {"accuracy": 0.2}, "issues": "unrequested index", "suggestion": "Κακό"},
        {"index": 2, "scores": {"accuracy": 0.4}, "issues": "valid issue", "suggestion": "Σωστό"},
    ])

    results = _parse_review_response(payload, retranslation_threshold=0.70, allowed_indices=[1, 3])
    assert len(results) == 1
    assert results[0].line_index == 1
    assert results[0].suggestion == "Σωστό"
    assert results[0].needs_retranslation is True


def test_apply_review_results_validates_suggestions_and_preserves_flags():
    """Invalid suggestions are rejected, Greek '?' is normalized, and prior QC flags survive."""
    from utils.review_pipeline import apply_review_results, ReviewResult

    rows = [
        {
            "original": "<i>Hello world</i>",
            "translated": "<i>Γεια σου κόσμε</i>",
            "translations": {"el": "<i>Γεια σου κόσμε</i>"},
            "needs_review": True,
            "review_issues": "Conformance: CPS high",
        },
        {
            "original": "Good morning",
            "translated": "Καλημέρα",
            "translations": {"el": "Καλημέρα"},
            "needs_review": True,
            "review_issues": "Glossary check",
        },
        {
            "original": "How are you doing",
            "translated": "Πώς τα πας;",
            "translations": {"el": "Πώς τα πας;"},
            "needs_review": True,
            "review_issues": "Prior QC note",
        },
        {
            "original": "How are you?",
            "translated": "Πώς είσαι;",
            "translations": {"el": "Πώς είσαι;"},
        },
        {
            "original": "Meet Eren today.",
            "translated": "Συνάντησε τον Έρεν σήμερα.",
            "translations": {"el": "Συνάντησε τον Έρεν σήμερα."},
        },
        {
            "original": "Untouched unrequested line.",
            "translated": "Αμετάβλητη γραμμή.",
            "translations": {"el": "Αμετάβλητη γραμμή."},
        },
        {
            "original": "Watch out!",
            "translated": "Πρόσεχε!",
            "translations": {"el": "Πρόσεχε!"},
            "needs_review": True,
            "review_issues": "Conformance: line too long",
        },
    ]

    glossary = {"terms": [{"term": "Eren", "translation": "Έρεν", "type": "person"}]}

    results = [
        # 0: drops <i> tags -> must be rejected
        ReviewResult(
            line_index=0,
            scores={"accuracy": 0.4},
            avg_score=0.4,
            issues="Dropped italic tags test",
            suggestion="Γεια σου κόσμε",
            needs_retranslation=True,
        ),
        # 1: prompt leak -> must be rejected
        ReviewResult(
            line_index=1,
            scores={"accuracy": 0.4},
            avg_score=0.4,
            issues="Prompt leak test",
            suggestion="[prev] Previous line context",
            needs_retranslation=True,
        ),
        # 2: untranslated Latin with '?' in Greek -> must be rejected
        ReviewResult(
            line_index=2,
            scores={"accuracy": 0.4},
            avg_score=0.4,
            issues="Untranslated Latin question",
            suggestion="How are you doing?",
            needs_retranslation=True,
        ),
        # 3: Greek suggestion with Latin '?' -> normalized to ';' before writing
        ReviewResult(
            line_index=3,
            scores={"accuracy": 0.5},
            avg_score=0.5,
            issues="More natural phrasing",
            suggestion="Τι κάνεις?",
            needs_retranslation=True,
        ),
        # 4: drops required glossary term -> must be rejected
        ReviewResult(
            line_index=4,
            scores={"glossary": 0.3},
            avg_score=0.3,
            issues="Wrong name",
            suggestion="Συνάντησε τον Άρμιν σήμερα.",
            needs_retranslation=True,
        ),
        # 5: unrequested index -> must be ignored
        ReviewResult(
            line_index=5,
            scores={"accuracy": 0.3},
            avg_score=0.3,
            issues="Should be ignored",
            suggestion="Αλλαγμένη γραμμή.",
            needs_retranslation=True,
        ),
        # 6: flagged only -> must preserve prior review_issues
        ReviewResult(
            line_index=6,
            scores={"tone": 0.75},
            avg_score=0.75,
            issues="Tone slightly informal",
            suggestion="",
            needs_retranslation=False,
        ),
    ]

    stats = apply_review_results(
        rows,
        results,
        lang_code="el",
        primary_code="el",
        glossary=glossary,
        requested_indices=[0, 1, 2, 3, 4, 6],
    )

    assert stats["retranslated"] == 1
    assert stats["rejected"] == 4

    # 0: tag-dropping suggestion rejected; prior QC flag preserved
    assert rows[0]["translated"] == "<i>Γεια σου κόσμε</i>"
    assert "Conformance: CPS high" in rows[0]["review_issues"]
    assert "Dropped italic tags test" in rows[0]["review_issues"]

    # 1: prompt leak rejected; prior QC flag preserved
    assert rows[1]["translated"] == "Καλημέρα"
    assert "Glossary check" in rows[1]["review_issues"]

    # 2: untranslated Latin with '?' rejected; prior QC flag preserved
    assert rows[2]["translated"] == "Πώς τα πας;"
    assert "Prior QC note" in rows[2]["review_issues"]

    # 3: Greek '?' normalized to ';'
    assert rows[3]["translated"] == "Τι κάνεις;"
    assert "?" not in rows[3]["translated"]
    assert rows[3]["translations"]["el"] == "Τι κάνεις;"

    # 4: glossary violation rejected
    assert rows[4]["translated"] == "Συνάντησε τον Έρεν σήμερα."

    # 5: unrequested cue untouched
    assert rows[5]["translated"] == "Αμετάβλητη γραμμή."
    assert "needs_review" not in rows[5]

    # 6: flagged cue preserves prior review_issues
    assert rows[6]["needs_review"] is True
    assert "Conformance: line too long" in rows[6]["review_issues"]
    assert "Tone slightly informal" in rows[6]["review_issues"]


def test_automated_review_does_not_blacklist_or_write_gold_tm(monkeypatch, tmp_path):
    """Automated reviewer suggestions must not blacklist prior text or write gold TM entries."""
    from utils import review_feedback
    from utils.review_pipeline import apply_review_results, ReviewResult

    monkeypatch.setattr(review_feedback, "DB_FILE", str(tmp_path / "feedback.db"))
    review_feedback._init()

    mock_blacklist_add = MagicMock()
    monkeypatch.setattr(review_feedback.blacklist, "add", mock_blacklist_add)

    mock_tm_instance = MagicMock()
    mock_tm_cls = MagicMock(return_value=mock_tm_instance)
    monkeypatch.setattr(review_feedback, "TranslationMemory", mock_tm_cls)
    monkeypatch.setattr(review_feedback.storage, "load_global_config", lambda: {"tm_enabled": True})

    rows = [
        {
            "original": "Good evening",
            "translated": "Καλημέρα",
            "translations": {"el": "Καλημέρα"},
        }
    ]
    results = [
        ReviewResult(
            line_index=0,
            scores={"accuracy": 0.4},
            avg_score=0.4,
            issues="Wrong time of day",
            suggestion="Καλησπέρα",
            needs_retranslation=True,
        )
    ]

    stats = apply_review_results(
        rows,
        results,
        project="proj",
        episode="S01E01",
        lang_code="el",
        primary_code="el",
        requested_indices=[0],
    )

    assert stats["retranslated"] == 1
    assert rows[0]["translated"] == "Καλησπέρα"
    assert not mock_blacklist_add.called
    assert not mock_tm_instance.add_translations.called

    # Human-approved feedback still blacklists and records gold TM entry
    review_feedback.record_feedback(
        project="proj",
        episode="S01E01",
        line_index=0,
        source="Good evening",
        bad_target="Καλημέρα",
        corrected_target="Καλησπέρα",
        reason="User edit in editor",
        lang_code="el",
        is_human_approved=True,
    )
    assert mock_blacklist_add.called
    mock_tm_instance.add_translations.assert_called_once_with(
        source_lines=["Good evening"],
        target_lines=["Καλησπέρα"],
        episode_name="S01E01",
        is_user_edited=True,
    )


def test_select_lines_for_review_overlapping_person_names_and_metacharacters():
    """Combined person regex matches overlapping names, duplicates, and regex metacharacters identically."""
    from utils.review_pipeline import _compile_person_pattern, select_lines_for_review

    glossary = {
        "terms": [
            {"term": "Al", "translation": "Αλ", "type": "person"},
            {"term": "al", "translation": "Αλ", "type": "person"},
            {"term": "Al Pacino", "translation": "Αλ Πατσίνο", "type": "person"},
            {"term": "Alan", "translation": "Άλαν", "type": "person"},
            {"term": "Sung", "translation": "Σουνγκ", "type": "person"},
            {"term": "Sung Jin-Woo", "translation": "Σουνγκ Τζιν-Γου", "type": "person"},
            {"term": "Dr. C++", "translation": "Δρ. C++", "type": "person"},
            {"term": "J.R. (Jr.)", "translation": "Τζ.Ρ. (Τζρ.)", "type": "person"},
            {"term": "   ", "translation": "", "type": "person"},
            {"term": "Tokyo", "translation": "Τόκιο", "type": "place"},
        ]
    }

    pattern = _compile_person_pattern(glossary)
    assert pattern is not None
    # Longest-first alternation matches full longer name rather than shorter prefix
    match = pattern.search("We met Al Pacino and Sung Jin-Woo yesterday.")
    assert match is not None and match.group(0) == "Al Pacino"

    rows = [
        {"original": "We walked through Tokyo calmly.", "translated": "Περπατήσαμε στο Τόκιο ήρεμα."},
        {"original": "We also balanced sunglasses here.", "translated": "Επίσης ισορροπήσαμε γυαλιά εδώ."},
        {"original": "<i>Al Pacino</i> arrived early.", "translated": "Ο Αλ Πατσίνο έφτασε νωρίς."},
        {"original": "Alan spoke with Sung Jin-Woo.", "translated": "Ο Άλαν μίλησε με τον Σουνγκ."},
        {"original": "Call Dr. C++ right now.", "translated": "Κάλεσε τον Δρ. τώρα."},
        {"original": "Ask J.R. (Jr.) about it.", "translated": "Ρώτα τον Τζ.Ρ. για αυτό."},
        {"original": "{\\fnArial}Nothing matches in tags.", "translated": "Τίποτα δεν ταιριάζει εδώ."},
        {"original": "Just a calm neutral sentence.", "translated": "Απλά μια ήρεμη πρόταση."},
    ]

    selected = select_lines_for_review(rows, glossary, max_review_pct=1.0, target_lang_code="el")
    assert set(selected) == {2, 3, 4, 5}


def test_select_lines_for_review_empty_and_non_person_glossaries():
    """Empty, None, or non-person glossaries skip person pattern compilation cleanly."""
    from utils.review_pipeline import _compile_person_pattern, select_lines_for_review

    rows = [
        {"original": "Normal line one.", "translated": "Κανονική γραμμή ένα."},
        {"original": "Normal line two.", "translated": "Κανονική γραμμή δύο."},
        {"original": "Normal line three.", "translated": "Κανονική γραμμή τρία."},
    ]

    for empty_glossary in (
        None,
        {},
        {"terms": None},
        {"terms": []},
        {"terms": [{"term": "Tokyo", "translation": "Τόκιο", "type": "place"}]},
    ):
        assert _compile_person_pattern(empty_glossary) is None
        assert select_lines_for_review(rows, empty_glossary, target_lang_code="el") == []


def test_select_lines_for_review_compiles_at_most_once_per_call(monkeypatch):
    """select_lines_for_review compiles zero regexes without persons and one regex with 200 persons."""
    import re
    from utils import review_pipeline

    compile_calls = 0
    real_compile = re.compile

    def counting_compile(*args, **kwargs):
        nonlocal compile_calls
        compile_calls += 1
        return real_compile(*args, **kwargs)

    monkeypatch.setattr(review_pipeline.re, "compile", counting_compile)

    rows = [
        {
            "original": f"Line {i} with Person{i % 20} talking calmly.",
            "translated": f"Γραμμή {i} με ομιλία ήρεμα.",
        }
        for i in range(200)
    ]

    # Empty glossary -> 0 re.compile calls
    review_pipeline.select_lines_for_review(rows, {"terms": []}, target_lang_code="el")
    assert compile_calls == 0

    # 200 person terms -> exactly 1 re.compile call (never per person or per cue)
    big_glossary = {
        "terms": [{"term": f"Person{i}", "translation": f"Άτομο{i}", "type": "person"} for i in range(200)]
    }
    selected = review_pipeline.select_lines_for_review(rows, big_glossary, target_lang_code="el")
    assert compile_calls == 1
    assert len(selected) > 0

