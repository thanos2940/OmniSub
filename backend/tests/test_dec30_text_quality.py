"""Subtitle text quality: cue breaks (#583), ledger JSON (#584), Greek articles and tonos (#586, #587),
language tags (#588), name homographs (#589), script guard flags (#593, #594), SRT cleaning (#595),
structured fallback (#596) and direct cue shifting (#597)."""

import json
import unicodedata
from unittest.mock import AsyncMock, patch

import pytest

from adk_agents.translator_agent import build_translation_prompt
from services import script_repair_service
from services.batch_translator import BatchTranslator, _ItemPlan
from services.disk_sync_service import DiskSyncService
from services.subtitle_timing import apply_export_offset, shift_file, shift_text
from utils import consistency, storage
from utils.cue_breaks import restore_cue_breaks
from utils.glossary_enforcer import enforce_glossary
from utils.jobs_manager import create_job
from utils.language_codes import (
    LANG_VARIANTS,
    matches_language,
    output_filename,
    output_filename_from_original,
    strip_lang_tag,
    to_code,
    variants_for,
)
from utils.language_profiles import PROFILES
from utils.llm_utils import iter_parsed_json_spans, parse_translations_from_text
from utils.qc_funnel import validate_line
from utils.script_guard import flag_rows
from utils.source_clean import clean_srt
from utils.structured_output import parse_structured
from utils.subtitle_naming import _LANG_SEGMENTS
from utils.text_normalize import (
    fix_japanese_name_greek_tonos,
    normalize_japanese_term,
    shift_greek_accent_to_first_syllable,
)

# --- #583 -------------------------------------------------------------------------------------------


def test_prompt_keeps_the_native_speaker_break():
    ass = build_translation_prompt([r"- Yes.\N- No."], "Greek", keep_speaker_breaks=True)
    assert r"1| - Yes.\N- No." in ass
    assert r"A literal \N inside" in ass and r"A literal \n inside" not in ass
    srt = build_translation_prompt(["- Yes.\n- No."], "Greek", keep_speaker_breaks=True)
    assert r"1| - Yes.\n- No." in srt
    assert r"A literal \n inside" in srt and r"A literal \N inside" not in srt
    assert "[format]" not in build_translation_prompt([r"One\Nline."], "Greek", keep_speaker_breaks=True)


@pytest.mark.parametrize("reply, source, expected", [
    (r"- Ναι.\n- Όχι.", r"- Yes.\N- No.", r"- Ναι.\N- Όχι."),
    (r"- Ναι.\N- Όχι.", r"- Yes.\N- No.", r"- Ναι.\N- Όχι."),
    ("- Ναι.\n- Όχι.", r"- Yes.\N- No.", r"- Ναι.\N- Όχι."),
    ("- Ναι. - Όχι.", r"- Yes.\N- No.", r"- Ναι.\N- Όχι."),
    (r"- Ναι.\n- Όχι.", "- Yes.\n- No.", "- Ναι.\n- Όχι."),
    ("<i>- Ναι. - Όχι.</i>", "<i>- Yes.\n- No.</i>", "<i>- Ναι.\n- Όχι.</i>"),
    (r"{\i1}- Ναι. - Όχι.{\i0}", r"{\i1}- Yes.\N- No.{\i0}", r"{\i1}- Ναι.\N- Όχι.{\i0}"),
    ("<i>- Ναι.</i> <i>- Όχι.</i>", "<i>- Yes.</i>\n<i>- No.</i>", "<i>- Ναι.</i>\n<i>- Όχι.</i>"),
    (r"{\i1}- Ναι.{\i0} {\i1}- Όχι.{\i0}", r"{\i1}- Yes.{\i0}\N{\i1}- No.{\i0}",
     r"{\i1}- Ναι.{\i0}\N{\i1}- Όχι.{\i0}"),
    # Not ours to touch: a literal soft wrap, a dash of the sentence itself, one speaker, tag contents.
    (r"Ένα\nδύο", r"One\ntwo", r"Ένα\nδύο"),
    ("- Ναι - ίσως. - Όχι.", "- Yes.\n- No.", "- Ναι - ίσως. - Όχι."),
    ("Ναι - ίσως.", "Yes - maybe.", "Ναι - ίσως."),
    (r"{\fnNoto}- Ναι.\n- Όχι.", r"{\fnNoto}- Yes.\N- No.", r"{\fnNoto}- Ναι.\N- Όχι."),
])
def test_restore_cue_breaks(reply, source, expected):
    assert restore_cue_breaks(reply, source) == expected


# --- #584 -------------------------------------------------------------------------------------------

_LEDGER = {"terms": [{"term": "citadel", "occurrences": [
    {"line_index": 0, "rendering": "Ακρόπολη"}, {"line_index": 1, "rendering": "Ακρόπολη"},
    {"line_index": 2, "rendering": "Ακρόπολη"}, {"line_index": 3, "rendering": "Κάστρο"}]}]}
_LEDGER_JSON = json.dumps(_LEDGER, ensure_ascii=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("response, found", [
    (_LEDGER_JSON, True),
    (f"Lines [0, 1, 2] agree.\n{_LEDGER_JSON}", True),
    (_LEDGER_JSON + "\nNote: {an8} tags were ignored.", True),
    ('{"status": "ok"}\n' + _LEDGER_JSON, True),
    (f"Here it is:\n```json\n{_LEDGER_JSON}\n```\nDone.", True),
    (_LEDGER_JSON.replace("}]}]}", "},]},]}"), True),
    ('{"terms": []}', False),
    ("no ledger, only [0, 1] and {an8}", False),
])
async def test_ledger_is_found_among_other_brackets(tmp_path, response, found):
    lines = [
        {"original": "Reach the Citadel now.", "translated": "Φτάσε στην Ακρόπολη τώρα."},
        {"original": "Defend the Citadel walls.", "translated": "Υπερασπίσου την Ακρόπολη."},
        {"original": "Leave the Citadel soon.", "translated": "Φύγε από την Ακρόπολη."},
        {"original": "Enter the Citadel quietly.", "translated": "Μπες στο Κάστρο ήσυχα."},
    ] + [{"original": "I don't think we can't wait.", "translated": "Δεν νομίζω."}] * 30
    with (
        patch("utils.storage.load_project_metadata", return_value={}),
        patch("utils.storage.project_dir", return_value=tmp_path),
        patch("utils.model_resolver.resolve_model", return_value="gemini-flash-lite-latest"),
        patch("adk_agents.llm_factory.generate", new=AsyncMock(return_value=response)),
    ):
        findings = await consistency.build_intra_episode_ledger(
            project_name="demo", parsed_srt=lines, target_lang_code="el", target_lang_name="Greek",
            reconcile_min_freq=2)
    if found:
        assert [(f["term"], [m["index"] for m in f["minority_lines"]]) for f in findings] == [("citadel", [3])]
    else:
        assert findings == []


def test_iter_parsed_json_spans_yields_every_value_in_order():
    assert list(iter_parsed_json_spans('a [1] b {x} c {"k": 2,}')) == [[1], {"k": 2}]
    assert list(iter_parsed_json_spans("")) == []


# --- #586 -------------------------------------------------------------------------------------------

_DECLINABLE = {"terms": [
    {"term": "Butcher", "translation": "Σφαγέας", "type": "term"},
    {"term": "Island", "translation": "Νήσος", "type": "term"},
    {"term": "Student", "translation": "Μαθητής", "type": "term"},
]}


@pytest.mark.parametrize("source, line", [
    ("Tell him or the Student.", "Πες σε αυτόν ή Student."),
    ("Or the Student, tell him.", "Ή Student, πες του."),
    ("Tell him or the Student.", "Πες σε αυτόν " + unicodedata.normalize("NFD", "ή") + " Student."),
    ("Tell him or the <i>Student</i>.", "Πες σε αυτόν ή <i>Student</i>."),
    ("To the shore or the Island.", "Στην ακτή ή Island."),
])
def test_the_word_or_is_not_a_greek_article(source, line):
    corrected, count = enforce_glossary([line], _DECLINABLE, [source], target_lang="Greek")
    assert (corrected, count) == ([line], 0)
    assert validate_line(source, line, "el", glossary=_DECLINABLE)   # left for the inflected repair


@pytest.mark.parametrize("line, expected", [
    ("Εδώ είναι η Island.", "Εδώ είναι η Νήσος."),
    ("Η Island χάθηκε.", "Η Νήσος χάθηκε."),
])
def test_the_real_article_still_allows_the_nominative(line, expected):
    corrected, count = enforce_glossary([line], _DECLINABLE, ["The Island."], target_lang="Greek")
    assert (corrected, count) == ([expected], 1)


# --- #587 -------------------------------------------------------------------------------------------


def _tonos(word):
    return sum(c in "\u0301\u0300\u0342" for c in unicodedata.normalize("NFD", word))


@pytest.mark.parametrize("word, expected", [
    ("Καΐτο", "Κάϊτο"), ("Ταΐτσι", "Τάϊτσι"), ("Μαΐρου", "Μάϊρου"), ("Καΰτο", "Κάϋτο"),
])
def test_moving_the_accent_leaves_one_tonos_and_keeps_the_dialytika(word, expected):
    for form in (word, unicodedata.normalize("NFD", word)):
        assert shift_greek_accent_to_first_syllable(form) == expected
        assert fix_japanese_name_greek_tonos(form, guess=True) == expected


@pytest.mark.parametrize("word, expected", [("ΚΑΪ\u0301ΤΟ", "ΚΑΪΤΟ"), ("ΚΑΫ\u0301ΤΟ", "ΚΑΫΤΟ")])
def test_capitals_lose_the_tonos_and_keep_the_dialytika(word, expected):
    assert fix_japanese_name_greek_tonos(word, guess=True) == expected
    assert _tonos(normalize_japanese_term("KAITO", word, True)) == 0


def test_japanese_term_gets_a_single_accent():
    assert normalize_japanese_term("Kaito", "Καΐτο", True) == "Κάϊτο"
    assert normalize_japanese_term("Kaito", "Καΐτο", False) == "Καΐτο"


# --- #588 -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("code", ["pt-BR", "es-419", "zh-Hans", "zh-Hant"])
def test_regional_tags_match_strip_and_stay_apart(code):
    low = code.lower()
    under = code.replace("-", "_")
    assert variants_for(code) == variants_for(under) == variants_for(f" {code.upper()} ") == {low, low.replace("-", "_")}
    for tag in (code, under):
        assert matches_language(f"Show.{tag}.srt", "Show", code)
        assert strip_lang_tag(f"Show.{tag}") == "Show"
        assert output_filename(f"Show.{tag}", code) == f"Show.{code}.srt"
        assert output_filename_from_original(f"Show.{tag}.ass", code) == f"Show.{code}.ass"
    assert not matches_language(f"Show.{code}.srt", "Show", code.split("-")[0])
    assert {low, low.replace("-", "_")} <= _LANG_SEGMENTS
    assert to_code(code) == code.split("-")[0]


def test_chinese_scripts_do_not_match_each_other():
    assert not matches_language("Show.zh-Hans.srt", "Show", "zh-Hant")
    assert not matches_language("Show.zh-Hant.srt", "Show", "zh-Hans")


def test_grk_is_greek_everywhere():
    assert to_code("grk") == to_code("GRK") == "el"
    assert matches_language("Show.grk.srt", "Show", "el")
    assert "grk" in LANG_VARIANTS["el"] and "grk" in _LANG_SEGMENTS
    assert PROFILES["el"].iso639_2 == ("ell", "gre")


@pytest.mark.parametrize("stem", ["Movie.1080p.WEB-DL", "Movie.DTS-HD", "Movie.Blu-Ray"])
def test_release_tokens_are_not_language_tags(stem):
    assert strip_lang_tag(stem) == stem


@pytest.mark.parametrize("language, tag", [
    ("Portuguese (Brazil)", "pt-BR"), ("Portuguese (Brazil)", "pt_BR"), ("Portuguese (Brazil)", "pt"),
    ("zh-Hans", "zh-Hans"), ("Greek", "grk"),
])
def test_disk_sync_sees_the_translation_and_does_not_queue_it_again(tmp_path, language, tag):
    media = tmp_path / "media" / "Show"
    media.mkdir(parents=True)
    video, source, target = media / "Show - S01E01.mkv", media / "Show - S01E01.en.srt", media / f"Show - S01E01.{tag}.srt"
    video.write_bytes(b"video")
    source.write_text("1\n00:00:01,000 --> 00:00:02,000\nHello\n", encoding="utf-8")
    target.write_text("1\n00:00:01,000 --> 00:00:02,000\nOla\n", encoding="utf-8")
    storage.create_project("Show", {"show_name": "Show", "target_language": language, "path": str(media)})
    storage.save_episode("Show", "S01E01", [
        {"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello", "translated": "Ola",
         "translations": {to_code(language): "Ola"}},
    ], {"arr_media_path": str(video), "arr_sub_path": str(source), "has_source_sub": True, "translated": True})

    result = DiskSyncService().sync_project_disk("Show", re_queue_removed=True)

    meta = storage.load_episode_metadata("Show", "S01E01")
    assert meta["arr_target_path"] == str(target)
    assert meta["arr_sub_path"] == str(source)
    assert result["success"] and result["queue_requeued"] == 0


def test_disk_sync_does_not_take_the_other_chinese_script(tmp_path):
    service = DiskSyncService()
    other = tmp_path / "Show - S01E01.zh-Hant.srt"
    other.write_text("1\n00:00:01,000 --> 00:00:02,000\nx\n", encoding="utf-8")
    assert service._find_matching_target_sub("S01E01", {}, [other], "zh-Hans") is None
    assert service._find_matching_target_sub("S01E01", {}, [other], "zh-Hant") == other


# --- #589 -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("line", [
    "Hey, Will!", "No, King!", "Ah, Hope!", "Oh, May!", "No, Young!",
    "Mark King", "Bill Young", "Grace Hope", "NO, WILL!",
])
def test_names_that_are_also_words_may_stay(line):
    assert validate_line(line, line, "es") == []


@pytest.mark.parametrize("line", ["No hope.", "A king.", "No will.", "May I?", "Will you come?", "Wait, no!"])
def test_english_left_in_place_is_still_reported(line):
    assert validate_line(line, line, "es")


# --- #593 -------------------------------------------------------------------------------------------


def _secondary_row(target=None):
    translations = {"el": "Καλημέρα"}
    if target is not None:
        translations["fr"] = target
    return {"original": "Good morning", "translated": "Καλημέρα", "translations": translations}


@pytest.mark.parametrize("target", [None, ""])
@pytest.mark.parametrize("primary", [None, "el"])
def test_a_missing_secondary_translation_is_no_wrong_script(target, primary):
    row = _secondary_row(target)
    assert flag_rows([row], "fr", primary) == 0
    assert "needs_review" not in row


def test_wrong_script_is_flagged_in_both_kinds_of_run():
    assert flag_rows([_secondary_row("Bonjour Καλημέρα")], "fr", "el") == 1
    legacy = {"original": "Major!", "translated": "Ταγмατάρχη!"}
    assert flag_rows([legacy], "el", "el") == 1 and legacy["needs_review"]


def test_batch_finalize_marks_a_missing_secondary_line_only_as_a_gap():
    rows = [_secondary_row("Bonjour") for _ in range(9)] + [_secondary_row()]
    plan = _ItemPlan(item={"id": "x"}, rows=rows, target_code="fr", is_primary=False, n_scenes=1)
    stats = BatchTranslator._finalize_item(plan)
    assert (stats["gap_count"], stats["review_count"], stats["ok"]) == (1, 1, True)
    assert rows[-1]["review_issues"] == "Translation missing — batch API gap"


# --- #594 -------------------------------------------------------------------------------------------

_NOTE = script_repair_service._REVIEW_NOTE
_TWIN = "Ταγματάρχ\u0430!"      # a Cyrillic a the scrub maps back
_STUCK = "Ταγ\u043c\u0430\u0449τάρχη!"   # a Cyrillic letter with no Greek twin


@pytest.mark.asyncio
@pytest.mark.parametrize("use_llm", [True, False])
async def test_scrubbed_rows_lose_only_the_wrong_script_note(use_llm):
    storage.save_global_config({"translation_engine": "model"})
    storage.create_project("Show", {"show_name": "Show", "target_language": "Greek"})

    def row(text, **extra):
        return {"original": "Major!", "translated": text, "translations": {"el": text}, **extra}

    storage.save_episode("Show", "S01E01", [
        row(_TWIN, needs_review=True, review_issues=_NOTE),
        row(_TWIN, needs_review=True, review_issues=f"{_NOTE}; Line too long"),
        row(_TWIN, needs_review=True),
        row("Ταγματάρχα!", needs_review=True, review_issues="Line too long"),
        row(_STUCK, needs_review=True, review_issues=_NOTE),
    ], {"translated": True})

    generate = AsyncMock(return_value="1| Ταγματάρχη!")
    with patch("adk_agents.llm_factory.generate", generate):
        await script_repair_service.repair_project_scripts(
            create_job("script_repair", project_name="Show"), "Show", model="fake", use_llm=use_llm, export=False)

    only, mixed, manual, unrelated, stuck = storage.load_episode("Show", "S01E01")["data"]
    assert only["translated"] == "Ταγματάρχα!"
    assert not only.get("needs_review") and not only.get("review_issues")
    assert mixed["needs_review"] and mixed["review_issues"] == "Line too long"
    assert manual["needs_review"]
    assert unrelated["needs_review"] and unrelated["review_issues"] == "Line too long"
    assert generate.await_count == (1 if use_llm else 0)
    assert bool(stuck.get("needs_review")) is not use_llm


# --- #595 -------------------------------------------------------------------------------------------


def _clean(*texts, gap_ms=200, **options):
    cues = []
    for i, text in enumerate(texts):
        start = i * (1000 + gap_ms)
        cues.append({"timecode": "00:00:%02d,%03d --> 00:00:%02d,%03d" % (
            *divmod(start, 1000), *divmod(start + 1000, 1000)), "original": text})
    return clean_srt(cues, options or None)[0]


def test_an_italic_sound_cue_leaves_nothing_behind():
    cues = _clean("<i>[DOOR SLAMS]</i>", "Who is there?", "<i>[MUSIC]</i>")
    assert [c["original"] for c in cues] == ["Who is there?"]
    assert cues[0]["timecode"].startswith("00:00:01,200")
    unmerged = _clean("<i>[DOOR SLAMS]</i>", "Hi.", merge_split_cues=False)
    assert [c["original"] for c in unmerged] == ["", "Hi."]


@pytest.mark.parametrize("text, expected", [
    ("<i>JOHN: Wait!</i>", "<i>Wait!</i>"),
    ("<i>JOHN:</i> Wait!", "Wait!"),
    ("- JOHN: Wait!", "- Wait!"),
    ("JOHN: Wait!\nMARY: Coming!", "Wait! Coming!"),
    ("Listen\nJOHN: Wait!", "Listen Wait!"),
    ("<i>[sighs] Fine.</i>", "<i>Fine.</i>"),
    ("<i>Valid italics.</i>", "<i>Valid italics.</i>"),
    ("Meet at 10:30.", "Meet at 10:30."),
])
def test_speaker_labels_and_italics(text, expected):
    assert [c["original"] for c in _clean(text)] == [expected]


# --- #596 -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("text", [
    "[]\n1| Ένα\n2| Δύο",
    "new terms: []\n\n1| Ένα\n2| Δύο",
    'notes: [1, 2]\n1| Ένα\n2| Δύο',
    '{"new_terms": [], "items": [{"i": 1, "t": "Ένα"}, {"i": 2, "t": "Δύο"}]}',
    '{"new_terms": [{"term": "x", "translation": "y"}], "rows": [{"index": 1, "text": "Ένα"}, {"index": 2, "text": "Δύο"}]}',
])
def test_stray_lists_do_not_hide_the_lines(text):
    assert [(r["index"], r["text"]) for r in parse_structured(text, expected_count=2)] == [(1, "Ένα"), (2, "Δύο")]


@pytest.mark.parametrize("text", [
    '{"lines": []}', '{"translations": []}', '{"lines": [{"i": 1, "t": ""}]}\n1| not this', "[]",
])
def test_an_explicitly_empty_answer_stays_empty(text):
    assert parse_structured(text, expected_count=1) == []


@pytest.mark.parametrize("text", [
    "1| Ένα\n2|  \n3| Τρία",
    '<line index="1">Ένα</line><line index="2"> </line><line index="3">Τρία</line>',
    "1: Ένα\n2:  \n3: Τρία",
])
def test_blank_lines_are_missing_lines(text):
    assert [r["index"] for r in parse_translations_from_text(text)] == [1, 3]


def test_a_header_followed_by_its_text_is_not_blank():
    parsed = parse_translations_from_text("1| Ένα\n2|\n- Δύο")
    assert [r["index"] for r in parsed] == [1, 2] and "Δύο" in parsed[1]["text"]


# --- #597 -------------------------------------------------------------------------------------------

_SRT = (
    "\ufeff1\r\n00:00:01,000 --> 00:00:02,500  X1:10 X2:20 Y1:5 Y2:9\r\n{\\an8}<b>Bold</b> <i>it</i>\r\n\r\n"
    '2\r\n00:00:03,000 --> 00:00:04,000\r\n<font color="#ff0000">Red</font> <u>u</u>\r\n\r\n\r\n'
)
_VTT = (
    "WEBVTT - title\n\nSTYLE\n::cue(b) { color: red }\n\nREGION\nid:fred\n\n"
    "NOTE\n00:01.000 --> 00:02.000\nstill a note\n\n"
    "intro\n00:01.000 --> 00:02.000 align:start line:10%\n<v Ann><b>Hi</b> <c.loud>you</c>\n\n"
    "59:59.000 --> 1:00:00.500\nBye\n"
)


def test_srt_shift_changes_only_the_times():
    later = shift_text(_SRT, "srt", 1500)
    assert later == (_SRT.replace("00:00:01,000 --> 00:00:02,500", "00:00:02,500 --> 00:00:04,000")
                     .replace("00:00:03,000 --> 00:00:04,000", "00:00:04,500 --> 00:00:05,500"))
    assert shift_text(later, ".SRT", -1500) == _SRT
    assert "00:00:00,000 --> 00:00:00,500" in shift_text(_SRT, "srt", -2000)
    assert "00:00:00,000 --> 00:00:00,000" in shift_text(_SRT, "srt", -9000)


def test_vtt_shift_keeps_blocks_settings_and_tags():
    assert shift_text(_VTT, "vtt", 2000) == (
        _VTT.replace("intro\n00:01.000 --> 00:02.000", "intro\n00:03.000 --> 00:04.000")
        .replace("59:59.000 --> 1:00:00.500", "01:00:01.000 --> 1:00:02.500"))
    assert "intro\n00:00.500 --> 00:01.500 align:start line:10%" in shift_text(_VTT, "vtt", -500)


@pytest.mark.parametrize("fmt", ["srt", "vtt"])
def test_text_without_cues_is_returned_as_it_came(fmt):
    assert shift_text("not a subtitle\n", fmt, 1000) == "not a subtitle\n"
    assert shift_text(_SRT, fmt, 0) == _SRT


def test_file_shift_and_export_offset_keep_the_formatting(tmp_path):
    path = tmp_path / "a.srt"
    path.write_bytes(_SRT.lstrip("\ufeff").encode("utf-8"))
    shift_file(path, 1000)
    written = path.read_bytes().decode("utf-8")
    assert "00:00:02,000 --> 00:00:03,500  X1:10" in written and "{\\an8}<b>Bold</b>" in written
    exported = apply_export_offset(_SRT, "srt", {"subtitle_offset_ms": 1000})
    assert '<font color="#ff0000">Red</font>' in exported


def test_ass_still_shifts():
    from tests.test_embedded_auto_extract import _SAMPLE_ASS
    assert "0:00:02.00,0:00:03.00" in shift_text(_SAMPLE_ASS, "ass", 1000)
