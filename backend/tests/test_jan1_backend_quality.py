"""Subtitle quality: ASS override blocks (#614), sign geometry (#615), SRT companions (#616), episode order (#617),
missing-line recovery (#618), kept terms (#620), quoted lines (#621), script repair (#622), SRT cleaning (#624),
structured output (#625), CJK tag units (#626) and layer unification (#627)."""

import copy
import json
import logging
import time
from unittest.mock import AsyncMock, patch

import pysubs2
import pytest

from services import agent_workspace, script_repair_service
from services.translation import line_recovery
from services.translation.export_formatter import _write_plain_srt_companion
from utils import ass_parser, storage
from utils.ass_parser import (
    _plain_to_ass_text,
    parse_ass,
    reconstruct_ass,
    strip_ass_overrides_to_plain_text,
    unify_layer_duplicates,
)
from utils.ass_sign_fit import _Item, _ItemIntervalIndex, _vband, fit_sign_events, fit_translated_sign_group
from utils.episode_summaries import EpisodeSummaryManager, natural_episode_sort_key
from utils.jobs_manager import create_job, jobs
from utils.qc_funnel import validate_line
from utils.script_guard import flag_rows, scrub_rows
from utils.source_clean import clean_srt, import_and_clean_srt
from utils.structured_output import parse_episode_summary, parse_new_terms, parse_structured
from utils.subtitle_conformance import _char_units, split_text_parts, wrap_text
from utils.text_normalize import sanitize_translation_text

PROJECT = "Jan1 Show"
TIMECODE = "00:00:01,000 --> 00:00:04,000"


@pytest.fixture(autouse=True)
def model_engine():
    storage.save_global_config({"translation_engine": "model"})


# --- #614 -------------------------------------------------------------------------------------------

ASS = ("[Script Info]\nScriptType: v4.00+\nPlayResX: 1920\nPlayResY: 1080\n\n[V4+ Styles]\n"
       "Format: Name, Fontname, Fontsize, Alignment\nStyle: Default,Arial,48,2\n\n[Events]\n"
       "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
       "Dialogue: 0,0:00:01.00,0:00:04.00,Default,,0,0,0,,%s\n")


@pytest.mark.parametrize("raw, prefix, visible", [
    (r"{ \i1}Hello world!{\i0}", r"{ \i1}", "Hello world!"),
    (r"{sign\an8\pos(960,80)}WELCOME TO TOKYO", r"{sign\an8\pos(960,80)}", "WELCOME TO TOKYO"),
    (r"{\an8{ \i1}Hello", r"{\an8 \i1}", "Hello"),
    (r"{\i1}Plain{\i0}", r"{\i1}", "Plain"),
])
def test_commented_override_blocks_are_tags_not_text(raw, prefix, visible):
    entry = parse_ass(ASS % raw)[0]
    assert entry["original"] == visible
    assert entry["_ass"]["prefix_tags"] == prefix
    assert strip_ass_overrides_to_plain_text(raw) == visible
    assert _plain_to_ass_text(raw) == visible
    entry["translated"] = "Γεια"
    out = reconstruct_ass([entry], original_content=ASS % raw)
    assert f",,{prefix}Γεια" in out


@pytest.mark.parametrize("raw, visible", [
    ("a {b} c", "a b c"),
    ("Keep {this} word", "Keep this word"),
    (r"{\i1Hello {world}", "Hello world"),
])
def test_plain_braces_keep_their_words(raw, visible):
    assert parse_ass(ASS % raw)[0]["original"] == visible
    assert strip_ass_overrides_to_plain_text(raw) == _plain_to_ass_text(raw) == visible


def test_long_unclosed_braces_do_not_backtrack():
    start = time.perf_counter()
    for text in ("{" + "a" * 50_000, "{a" * 20_000, "{x\\" + "y" * 50_000):
        ass_parser._CLOSED_OVERRIDE_RE.sub("", text)
    assert time.perf_counter() - start < 2.0


# --- #615 -------------------------------------------------------------------------------------------

LONG_SIGN_A = "Πολύ μεγάλη πινακίδα του σταθμού"
LONG_SIGN_B = "Άλλη μεγάλη επιγραφή στο κτίριο"


def _sign_subs(play_res_x, signs):
    subs = pysubs2.SSAFile()
    subs.info["PlayResX"], subs.info["PlayResY"] = str(play_res_x), "1080"
    subs.styles["Sign"] = pysubs2.SSAStyle(fontname="Arial", fontsize=50.0, alignment=8)
    raw = []
    for prefix, text, start, end in signs:
        ev = pysubs2.SSAEvent(start=start, end=end, style="Sign", text=prefix + text)
        subs.events.append(ev)
        raw.append((ev, prefix, text, "", start, end))
    return subs, raw


def test_a_later_sign_sees_the_wrapped_box_of_an_earlier_one():
    subs, raw = _sign_subs(600, [
        (r"{\an8\pos(300,100)}", LONG_SIGN_A, 0, 3000),
        (r"{\an2\pos(300,290)}", LONG_SIGN_B, 0, 3000),
    ])
    assert fit_sign_events(subs, raw) == 2
    first, second = (ev.text for ev in subs.events)
    assert first.count("\\N") == 1                          # 100..220 now
    assert "\\N" not in second and "\\fscx" in second       # two lines would reach up to 170


def test_signs_with_room_still_wrap():
    subs, raw = _sign_subs(600, [
        (r"{\an8\pos(300,100)}", LONG_SIGN_A, 0, 3000),
        (r"{\an2\pos(300,600)}", LONG_SIGN_B, 0, 3000),
    ])
    assert fit_sign_events(subs, raw) == 2
    assert all(ev.text.count("\\N") == 1 for ev in subs.events)


def test_every_frame_of_an_animated_sign_is_refreshed():
    subs, raw = _sign_subs(600, [
        (r"{\an8\pos(300,100)}", LONG_SIGN_A, 0, 1000),
        (r"{\an8\pos(300,101)}", LONG_SIGN_A, 1000, 2000),
        (r"{\an2\pos(300,290)}", LONG_SIGN_B, 1200, 2000),   # only on screen with the second frame
    ])
    assert fit_sign_events(subs, raw) == 3
    assert [ev.text.count("\\N") for ev in subs.events] == [1, 1, 0]


def _item(text, y, an, fscx=100.0):
    return _Item(pysubs2.SSAEvent(text=text), "", text, "", 300.0, y, an, 50.0, fscx, False, 0, 3000)


def test_the_group_fitter_updates_items_with_and_without_an_index():
    first, second = _item(LONG_SIGN_A, 100.0, 8), _item(LONG_SIGN_B, 290.0, 2)
    hidden = _item(LONG_SIGN_A, 100.0, 8, fscx=0.0)
    assert fit_translated_sign_group([first, hidden], 600.0, [first, hidden, second]) == 1
    assert first.lines == 2 and _vband(first, first.lines) == (100.0, 220.0)
    assert hidden.lines == 1 and hidden.ev.text == LONG_SIGN_A
    assert fit_translated_sign_group([second], 600.0, [first, hidden, second]) == 1
    assert second.lines == 1 and second.fscx < 100.0


def test_update_item_matches_a_fresh_index():
    items = [_item(LONG_SIGN_A, 100.0, 8), _item(LONG_SIGN_B, 290.0, 2)]
    index = _ItemIntervalIndex(items)
    items[0].text, items[0].lines, items[1].fscx = "α\nβ", 2, 70.0
    for it in items:
        index.update_item(it)
    assert index._entries == _ItemIntervalIndex(items)._entries


# --- #616 and #627 ----------------------------------------------------------------------------------

def _layer(original, translations, *, name="", kind="dialogue", style="Default", start=1000, end=4000, **extra):
    return {"original": original, "timecode": TIMECODE, "translations": dict(translations),
            "translated": translations.get("el", ""),
            "_ass": {"kind": kind, "style": style, "name": name, "start_ms": start, "end_ms": end}, **extra}


def _companion(tmp_path, rows, lang="el", primary="el"):
    path = _write_plain_srt_companion(rows, tmp_path / "ep.mkv", lang, global_config={}, primary_lang_code=primary)
    with open(path, encoding="utf-8-sig") as f:
        return f.read()


@pytest.mark.parametrize("with_times", [True, False])
def test_companion_writes_stacked_layers_once(tmp_path, with_times):
    rows = [_layer("Wait!", {"el": "Περίμενε!"}), _layer("Wait!", {"el": "Στάσου!"}),
            _layer("Go!", {"el": "Πάμε!"})]
    later = _layer("Wait!", {"el": "Κάτσε!"}, start=9000, end=10000)
    later["timecode"] = "00:00:09,000 --> 00:00:10,000"
    rows.append(later)
    if not with_times:
        for row in rows:
            del row["_ass"]["start_ms"], row["_ass"]["end_ms"]
    before = copy.deepcopy(rows)
    out = _companion(tmp_path, rows)
    assert out.count("-->") == 3
    assert "Περίμενε!" in out and "Πάμε!" in out and "Κάτσε!" in out and "Στάσου!" not in out
    assert rows == before


def test_companion_uses_a_translation_only_a_later_layer_has(tmp_path):
    out = _companion(tmp_path, [_layer("Wait!", {"el": ""}), _layer("Wait!", {"el": "Στάσου!"})])
    assert out.count("-->") == 1 and "Στάσου!" in out


def test_secondary_language_layers_never_take_the_primary_text(tmp_path):
    rows = [_layer("Wait!", {"el": "Περίμενε!"}), _layer("Wait!", {"el": "Περίμενε!", "fr": "Attends !"})]
    assert "Attends !" in _companion(tmp_path, rows, lang="fr")
    assert unify_layer_duplicates(rows, lang_code="fr", primary_lang_code="el") == 1
    assert [r["translations"]["fr"] for r in rows] == ["Attends !"] * 2
    assert [r["translated"] for r in rows] == ["Περίμενε!"] * 2
    only_greek = [_layer("Wait!", {"el": "Α"}), _layer("Wait!", {"el": "Β"})]
    assert unify_layer_duplicates(only_greek, lang_code="fr") == 0
    assert all("fr" not in r["translations"] for r in only_greek)


def test_named_speakers_keep_their_own_line():
    rows = [_layer("I'm tired.", {"el": "Είμαι κουρασμένος."}, name="John"),
            _layer("I'm tired.", {"el": "Είμαι κουρασμένη."}, name="Mary"),
            _layer("I'm tired.", {"el": "Κουράστηκα."}, name="john")]
    assert unify_layer_duplicates(rows, lang_code="el", primary_lang_code="el") == 1
    assert [r["translated"] for r in rows] == ["Είμαι κουρασμένος.", "Είμαι κουρασμένη.", "Είμαι κουρασμένος."]


@pytest.mark.parametrize("names, extra", [
    (("John", ""), {}),
    (("", "John"), {}),
    (("Sign", "Default"), {}),
    (("John", "Mary"), {"kind": "sign"}),
    (("John", "Mary"), {"style": "OP-ENG"}),
])
def test_layers_without_two_named_speakers_are_one_line(names, extra):
    rows = [_layer("Go!", {"el": text}, name=name, **extra) for name, text in zip(names, ("Πάμε!", "Φύγε!"))]
    assert unify_layer_duplicates(rows, lang_code="el") == 1
    assert [r["translated"] for r in rows] == ["Πάμε!", "Πάμε!"]


def test_the_speaker_helpers_are_shared():
    assert agent_workspace.speaker_of is ass_parser.speaker_of
    assert agent_workspace.layer_key is ass_parser.layer_key
    assert agent_workspace._NOT_SPEAKERS is ass_parser._NOT_SPEAKERS


# --- #617 -------------------------------------------------------------------------------------------

def _previous(names, episode, count=3):
    storage.create_project(PROJECT, {"show_name": PROJECT, "target_language": "Greek"})
    mgr = EpisodeSummaryManager(PROJECT)
    storage.write_json_atomic(mgr._file, {n: f"summary of {n}" for n in names})
    return [item["episode"] for item in mgr.get_previous_summaries(episode, count=count)]


PADDED = [f"Show S01E{n:02d}" for n in range(1, 101)]
UNPADDED = [f"Episode {n}" for n in range(1, 13)]


@pytest.mark.parametrize("names, episode, expected", [
    (PADDED, "Show S01E100", ["Show S01E97", "Show S01E98", "Show S01E99"]),
    (PADDED, "Show S01E11", ["Show S01E08", "Show S01E09", "Show S01E10"]),
    (PADDED[:-1], "Show S01E100", ["Show S01E97", "Show S01E98", "Show S01E99"]),
    (UNPADDED, "Episode 2", ["Episode 1"]),
    ([n for n in UNPADDED if n != "Episode 10"], "Episode 10", ["Episode 7", "Episode 8", "Episode 9"]),
    (["S02E01", "S01E12", "S01E02"], "S02E02", ["S01E02", "S01E12", "S02E01"]),
    (["Pilot", "12 Monkeys", "Finale"], "Zero", ["12 Monkeys", "Finale", "Pilot"]),
])
def test_previous_summaries_follow_the_episode_numbers(names, episode, expected):
    assert _previous(reversed(names), episode) == expected


def test_the_sort_key_is_total_and_the_endpoint_uses_it():
    import asyncio
    from routers.summaries import get_episode_summaries
    names = ["ep 1", "Ep 1", "Ep 01", "2", "Ep", "", "Ep 1b", "Ep ²"]
    assert sorted(names, key=natural_episode_sort_key) == sorted(reversed(names), key=natural_episode_sort_key)
    _previous(reversed(UNPADDED), "Episode 1")
    assert list(asyncio.run(get_episode_summaries(PROJECT))) == UNPADDED


# --- #618 -------------------------------------------------------------------------------------------

GLOSSARY = {"terms": [{"term": "Rin", "translation": "Ρίνα", "type": "character"}]}


def _recovery_kwargs(rows, **extra):
    return dict(project_name=PROJECT, episode_name="E01", parsed_srt=rows, translated_map={},
                target_lang_name="Greek", model_name="gemini-2.5-flash", rate_limiter=None,
                primary_lang_code="el", is_japanese=False, **extra)


def _lines(*texts):
    return json.dumps({"lines": [{"i": i, "t": t} for i, t in enumerate(texts, start=1)]}, ensure_ascii=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["el", "el-GR"])
async def test_recovered_lines_get_the_shared_final_pass(monkeypatch, code):
    """A Latin "A" in a Greek word and a glossary name without its tonos, batched and one at a time."""
    rows = [{"original": "Rin left.", "translated": "", "translations": {}}]
    bad, good = "Aντίο, η Ρινα έφυγε.", "Αντίο, η Ρίνα έφυγε."
    monkeypatch.setattr("adk_agents.llm_factory.generate", AsyncMock(return_value=_lines(bad)))
    batched = await line_recovery._translate_missing_lines_with_context(
        line_indices=[0], target_lang_code=code, glossary=GLOSSARY, translate_lyrics=True, **_recovery_kwargs(rows))
    assert batched == {0: good}
    monkeypatch.setattr("adk_agents.llm_factory.generate", AsyncMock(return_value=bad))
    single = await line_recovery._translate_missing_line_with_context(
        line_idx=0, target_lang_code=code, glossary=GLOSSARY, **_recovery_kwargs(rows))
    assert single == good


@pytest.mark.asyncio
async def test_single_line_recovery_restores_the_speakers_and_reports_issues(monkeypatch):
    rows = [{"original": "- Who is there?\n- It's me.", "translated": "", "translations": {}}]
    monkeypatch.setattr("adk_agents.llm_factory.generate", AsyncMock(return_value="- Ποιος είναι; - Εγώ είμαι."))
    kwargs = _recovery_kwargs(rows, glossary={}, target_lang_code="el", line_idx=0)
    assert await line_recovery._translate_missing_line_with_context(**kwargs) == "- Ποιος είναι;\n- Εγώ είμαι."
    monkeypatch.setattr("adk_agents.llm_factory.generate", AsyncMock(return_value="Who is there my friend"))
    issues = {}
    assert await line_recovery._translate_missing_line_with_context(issues_out=issues, **kwargs)
    assert any("untranslated" in issue for issue in issues[0])


@pytest.mark.asyncio
async def test_project_recovery_fills_layers_and_keeps_other_notes(monkeypatch):
    monkeypatch.setattr(line_recovery, "auto_export_translated_subtitle", lambda *a, **k: None)
    storage.create_project(PROJECT, {"show_name": PROJECT, "target_language": "Greek"})
    layers = [_layer("Wait for me, please!", {}, style=style) for style in ("Border", "Fill")]
    layers[0].update(needs_review=True, review_issues="Translation missing — API failure | Check the tone")
    other = _layer("Wait for me, please!", {"el": "Περίμενέ με!"}, start=9000, end=10000)
    bad = _layer("Nobody is coming today.", {}, start=5000, end=6000)
    storage.save_episode(PROJECT, "S01E01", [*layers, other, bad], {"translated": True})
    monkeypatch.setattr("adk_agents.llm_factory.generate", AsyncMock(
        return_value=_lines("Στάσου, σε παρακαλώ!", "Κάτι άλλο!", "Nobody is coming today.")))

    job_id = create_job("translate_missing", project_name=PROJECT)
    await line_recovery.translate_project_missing_lines(job_id, PROJECT)

    assert jobs[job_id].status == "completed" and "3 missing line(s) out of 3" in jobs[job_id].message
    a, b, untouched, flagged = storage.load_episode(PROJECT, "S01E01")["data"]
    assert a["translated"] == b["translated"] == a["translations"]["el"] == b["translations"]["el"] \
        == "Στάσου, σε παρακαλώ!"
    assert a["review_issues"] == f"Check the tone | {line_recovery.RECOVERED_NOTE}"
    assert b["review_issues"] == line_recovery.RECOVERED_NOTE and b["needs_review"]
    assert untouched["translated"] == "Περίμενέ με!" and not untouched.get("needs_review")
    assert "untranslated" in flagged["review_issues"] and line_recovery.RECOVERED_NOTE in flagged["review_issues"]


# --- #620 -------------------------------------------------------------------------------------------

KEPT = {"terms": [{"term": t, "translation": "", "keep_original": True}
                  for t in ("Stark", "Stark Industries", "Attack on Titan", "One Piece", "S.H.I.E.L.D. Agents")]}


@pytest.mark.parametrize("code", ["el", "ru", "ja", "ar"])
@pytest.mark.parametrize("term", ["Stark Industries", "Attack on Titan", "One Piece", "S.H.I.E.L.D. Agents"])
def test_kept_terms_are_no_untranslated_line(code, term):
    assert validate_line(term, term, code, KEPT) == []
    assert validate_line(f"<i>{term}!</i>", f"<i>{term}!</i>", code, KEPT) == []
    assert validate_line(f"Go to {term} now", f"Go to {term} now", code, KEPT)


@pytest.mark.parametrize("code, source, text", [
    ("el", "We love Attack on Titan", "Λατρεύουμε Attack on Titan"),
    ("ru", "This is Stark Industries", "Это Stark Industries"),
    ("ja", "I love One Piece", "One Pieceが好き"),
    ("ar", "And One Piece too", "وOne Piece"),
])
def test_kept_terms_inside_a_translated_line(code, source, text):
    assert validate_line(source, text, code, KEPT) == []


def test_only_kept_terms_of_the_source_are_left_out():
    assert validate_line("I like this show", "One Piece forever", "el", KEPT)
    assert validate_line("The Starkly lit room", "Starkly Starkly", "el", KEPT)
    assert validate_line("Stark Industries", "Stark Industries", "el")


# --- #621 -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("source, text, expected", [
    ('"Run!"', '"Τρέχα!"', '"Τρέχα!"'),
    ("“To be or not to be.”", "“Να ζει κανείς ή να μη ζει.”", "“Να ζει κανείς ή να μη ζει.”"),
    ("'Matt.'", "'Ματ.'", "'Ματ.'"),
    ("'I don't know.'", "'Δεν ξέρω.'", "'Δεν ξέρω.'"),
    ('"Run!"', "“Τρέχα!”", "“Τρέχα!”"),
    ('"Run!"', "«Τρέχα!»", "«Τρέχα!»"),
    ("«Run!»", '"Τρέχα!"', '"Τρέχα!"'),
    ('<i>"Run!"</i>', '<i>"Τρέχα!"</i>', '<i>"Τρέχα!"</i>'),
    (r'{\an8}"Run!"', r'{\an8}"Τρέχα!"', r'{\an8}"Τρέχα!"'),
    ('"Run!"\n"Now!"', '"Τρέχα!"\n"Τώρα!"', '"Τρέχα!"\n"Τώρα!"'),
    ('"Go -> left"', '"Πήγαινε -> αριστερά"', '"Πήγαινε -> αριστερά"'),
    # leaks are still unwrapped
    ('"Run!"', '"Run!" -> "Τρέχα!"', '"Τρέχα!"'),
    ('"Run!"', '"Run! -> Τρέχα!"', '"Τρέχα!"'),
    ('"Run!"', '"EL: Τρέχα!"', '"Τρέχα!"'),
    ('"Run!"', "Run! -> Τρέχα!", "Τρέχα!"),
    # no quoted source: as before
    ("Run!", '"Τρέχα!"', "Τρέχα!"),
    (None, '"Τρέχα!"', "Τρέχα!"),
    ("Run!", "“Τρέχα!”", "Τρέχα!"),
    ('"Yes", he said, "no"', '"Ναι"', "Ναι"),
    ('"Run!"', "Τρέχα!", "Τρέχα!"),
])
def test_outer_quotes_follow_the_source(source, text, expected):
    assert sanitize_translation_text(text, source_text=source, target_lang="Greek", target_lang_code="el") == expected


# --- #622 -------------------------------------------------------------------------------------------

BAD = "Η Σyντεxνία ήρθε שלום."


def _row(original, translated, **extra):
    return {"original": original, "translated": translated, "translations": {"el": translated}, **extra}


def test_shared_guards_leave_passthrough_cues_alone():
    sign = _row("m 0 0 l 5 5", "Δεv שלום", _ass={"kind": "drawing", "translatable": False})
    song = _row("La la land", "Δεv שלום", _ass={"kind": "lyrics", "translatable": True})
    before = copy.deepcopy([sign, song])
    assert scrub_rows([sign, song], "el", "el", translate_lyrics=False) == 0
    assert flag_rows([sign, song], "el", "el", translate_lyrics=False) == 0
    assert [sign, song] == before
    assert scrub_rows([sign, song], "el", "el") == 1 and flag_rows([sign, song], "el", "el") == 1
    assert sign == before[0]


@pytest.fixture
def child():
    parent = "Jan1 Parent"
    storage.create_project(parent, {"show_name": parent, "target_language": "Greek", "glossary": {
        "terms": [{"term": "Guild", "translation": "Συντεχνία"}]}})
    storage.create_project(PROJECT, {"show_name": PROJECT, "target_language": "Greek", "parent_project": parent,
                                     "translate_lyrics": False, "glossary": {"terms": []}})
    return PROJECT


async def _repair(project, reply):
    generate = AsyncMock(return_value=reply)
    with patch("adk_agents.llm_factory.generate", generate):
        job_id = create_job("script_repair", project_name=project)
        await script_repair_service.repair_project_scripts(job_id, project, model="fake-model", export=False)
    assert jobs[job_id].status == "completed", jobs[job_id].message
    return jobs[job_id].result, generate


@pytest.mark.asyncio
async def test_script_repair_rejects_a_rewrite_that_drops_an_inherited_term(child):
    storage.save_episode(child, "S01E01", [
        _row("The Guild came today.", BAD, needs_review=True, review_issues="Check the tone")], {"translated": True})
    result, generate = await _repair(child, "1| Η ομάδα ήρθε σήμερα.")
    assert result["lines_repaired"] == 0 and result["lines_flagged"] == 1
    assert "Συντεχνία" in generate.await_args.kwargs["prompt"]
    row = storage.load_episode(child, "S01E01")["data"][0]
    assert "ομάδα" not in row["translated"]
    assert "Check the tone" in row["review_issues"] and "Wrong-script" in row["review_issues"]


@pytest.mark.asyncio
async def test_script_repair_accepts_a_good_rewrite_and_skips_signs(child):
    note = "Wrong-script characters in translation | Check the tone"
    drawing = _row("m 0 0 l 5 5", "Δεv שלום", _ass={"kind": "drawing", "translatable": False})
    song = _row("La la land", "Δεv שלום", _ass={"kind": "lyrics", "translatable": True})
    storage.save_episode(child, "S01E01", [
        _row("The Guild came today.", BAD, needs_review=True, review_issues=note), drawing, song],
        {"translated": True})
    found = script_repair_service.collect_project_issues(child, "el")
    assert [t["index"] for t in found["tickets"]] == [0]
    result, generate = await _repair(child, "1| Η Συντεχνία ήρθε σήμερα.")
    assert result["lines_repaired"] == 1 and generate.await_count == 1
    rows = storage.load_episode(child, "S01E01")["data"]
    assert rows[0]["translated"] == "Η Συντεχνία ήρθε σήμερα." and rows[0]["review_issues"] == "Check the tone"
    assert [r["translated"] for r in rows[1:]] == ["Δεv שלום"] * 2
    assert storage.load_project_metadata(child)["glossary"]["terms"] == []


# --- #624 -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("<I>Previously on the show...</I>", "<i>Previously on the show...</i>"),
    ("<I>Mixed</i> <B>bold</B>", "<i>Mixed</i> bold"),
    ("- Who is there?\n- It's me.", "- Who is there?\n- It's me."),
    ("- Who is there?\r\n\r\n–  It's me.", "- Who is there?\n– It's me."),
    ("<I>- Who?\n- Me.</I>", "<i>- Who?\n- Me.</i>"),
    ("- Who?\n<i>- Me.</i>", "- Who?\n<i>- Me.</i>"),
    ("<i>\n- Who?\n- Me.</i>", "<i>- Who?\n- Me.</i>"),
    ("- Who is\nthere?\n- Me.", "- Who is there?\n- Me."),
    ("[DOOR SLAMS]\n- Who?\n- Me.\n[BANG]", "- Who?\n- Me."),
    ("- [sighs]\n- Hello.", "- Hello."),
    ("- JOHN: Hi.\n- <I>MARY: Yo.</I>", "- Hi.\n- <i>Yo.</i>"),
    ("A wrapped line\nof  plain prose", "A wrapped line of plain prose"),
])
def test_clean_srt_keeps_italics_and_speakers(text, expected):
    assert [c["original"] for c in clean_srt([{"timecode": TIMECODE, "original": text}])[0]] == [expected]


def test_clean_srt_drops_emptied_uppercase_italics():
    assert clean_srt([{"timecode": TIMECODE, "original": "<I>[MUSIC]</I>"}])[0] == []


def test_importing_again_keeps_translations_of_cues_stored_on_one_line():
    """Episodes imported before #624 hold "- A? - B." on one line: the same source, so the work is not lost."""
    storage.create_project(PROJECT, {"show_name": PROJECT, "target_language": "Greek"})
    storage.save_episode(PROJECT, "S01E01", [
        _row("- Who is there? - It's me.", "- Ποιος είναι; - Εγώ.", timecode=TIMECODE)], {"translated": True})
    import_and_clean_srt(PROJECT, "S01E01", f"1\n{TIMECODE}\n- Who is there?\n- It's me.\n", filename="a.srt")
    row = storage.load_episode(PROJECT, "S01E01")["data"][0]
    assert row["original"] == "- Who is there?\n- It's me."
    assert row["translated"] == "- Ποιος είναι; - Εγώ."


# --- #625 -------------------------------------------------------------------------------------------

PAYLOAD = json.dumps({"lines": [{"i": 1, "t": "Ένα"}, {"i": 2, "t": "Δύο"}],
                      "new_terms": [{"term": "Rin", "translation": "Ριν"}],
                      "episode_summary": "They meet."}, ensure_ascii=False)


@pytest.mark.parametrize("preamble", ["", "Translated lines [1, 2]:\n", 'See [1, 2], {"note": "x"} and []:\n```json\n'])
def test_a_bracketed_preamble_does_not_hide_the_payload(preamble):
    text = preamble + PAYLOAD
    assert [(r["index"], r["text"]) for r in parse_structured(text, expected_count=2)] == [(1, "Ένα"), (2, "Δύο")]
    assert parse_new_terms(text) == [{"term": "Rin", "translation": "Ριν", "type": "other"}]
    assert parse_episode_summary(text) == "They meet."


@pytest.mark.parametrize("text", ['{"lines": []}', 'Lines [1, 2]: {"lines": []}',
                                  'Lines [1, 2]: {"lines": [{"i": 1, "t": ""}]}'])
def test_an_explicit_empty_answer_is_no_text_fallback(text):
    with patch("utils.structured_output.parse_translations_from_text") as fallback:
        assert parse_structured(text + "\n1| not a line") == []
    fallback.assert_not_called()


def test_parts_of_the_payload_are_not_read_as_lines():
    text = '{"lines": [], "new_terms": [{"term": "Rin", "translation": "Ριν", "line": 3}]}'
    assert parse_structured(text) == []


def test_no_json_still_warns_and_falls_back(caplog):
    with caplog.at_level(logging.WARNING, logger="omnisub.structured_output"):
        assert [r["text"] for r in parse_structured("1| Ένα\n2| Δύο")] == ["Ένα", "Δύο"]
    assert "no valid JSON found" in caplog.text
    assert parse_new_terms("nothing [1]") == [] and parse_episode_summary("nothing [1]") == ""


# --- #626 -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text, units", [
    ("<i>あい</i>う", ["<i>あ", "い</i>", "う"]),
    ("<b><i>あ</i></b>い", ["<b><i>あ</i></b>", "い"]),
    (r"{\i1}あい{\i0}う", [r"{\i1}あ", r"い{\i0}", "う"]),
    (r"あ{\i0\b0}い{\r}う", [r"あ{\i0\b0}", r"い{\r}", "う"]),
    (r"あ{\i0\b1}い", ["あ", r"{\i0\b1}い"]),
    (r"あ{\rAlt}い{\i1}", ["あ", r"{\rAlt}い{\i1}"]),
    (r"</i>あ", ["</i>あ"]),
    (r"{\an8}<i></i>", [r"{\an8}<i></i>"]),
    ("", []),
])
def test_char_units_carry_their_tags(text, units):
    assert _char_units(text) == units
    assert "".join(units) == text


@pytest.mark.parametrize("lang, first, second", [
    ("ja", "今日はとても良い天気です", "明日も晴れるといいなあと"),
    ("zh", "今天的天气真的非常好啊我", "明天也希望是个大晴天才行"),
    ("th", "วันนี้อากาศดีมาก", "พรุ่งนี้ก็คงดีนะ"),
])
@pytest.mark.parametrize("opening, closing", [("<i>", "</i>"), (r"{\i1}", r"{\i0}"), (r"<b>{\i1}", r"{\i0}</b>")])
def test_closing_tags_stay_on_their_line(lang, first, second, opening, closing):
    text = f"{opening}{first}{closing}{second}"
    lines = wrap_text(text, 16, 2, target_lang_code=lang).split("\n")
    assert len(lines) > 1 and "".join(lines) == text
    assert not any(line.startswith(("</", r"{\i0}")) for line in lines)
    for part in split_text_parts(text * 2, 14, 1, target_lang_code=lang):
        for shell in ("<i></i>", "<b></b>", r"{\i1}{\i0}"):
            assert shell not in part


def test_tagged_punctuation_does_not_open_a_line():
    text = "あいうえおかきくけこさ<i>。</i>たちつてとなにぬねのは"
    for line in wrap_text(text, 12, 2, target_lang_code="ja").split("\n"):
        assert not line.startswith("<i>。")
