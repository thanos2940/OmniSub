"""
Wrong-line guard
================
A model that skips one line but keeps counting puts every later translation on the line before
it. ``utils.line_alignment`` scores how well a translation fits a source line (length, end
punctuation, questions, numbers, names, sentence breaks — learned from the library) and finds
such runs; ``repair_reply`` puts a short reply back in order. These tests pin that behaviour on a
small dialogue: aligned text is left alone, a shifted run is found, a duplicated answer is found,
and a reply that skipped a line is repaired.
"""

from utils import line_alignment as la

LINES = [
    "Where were you last night?", "I was at the station, waiting for Johnny.", "He never came.",
    "That's not like him at all!", "I know. I called him three times.", "Did he answer?", "No.",
    "We should go to his place at 9.", "It's late. Let's wait until morning, okay?", "Fine, but I'm not sleeping.",
    "Neither am I!", "Look! There's someone at the door.", "Who is it?", "Police. Open up!",
    "What do you want from us at 3 in the morning?", "Your friend Johnny Walker is in the hospital.",
    "Is he alive?", "Yes. He was hit by a car on Route 66, but he'll live.", "Oh, thank God!", "Can we see him?",
    "Tomorrow. Visiting hours start at 10.", "Thank you, officer.", "Get some sleep.", "Good night.",
]
GOOD = [f"Ελ: {s}" for s in LINES]   # stands in for a translation that keeps each line's shape


def test_aligned_translation_is_left_alone():
    assert la.misplaced(LINES, GOOD, "el") == {}


def test_shifted_run_is_found():
    shifted = list(GOOD)
    for i in range(8, 18):              # lines 9-18 carry the translation of the next line
        shifted[i] = GOOD[i + 1]
    found = la.misplaced(LINES, shifted, "el")
    assert sorted(found) == list(range(8, 18))
    assert all(v["belongs_to"] == i + 1 for i, v in found.items())


def test_untranslated_lines_are_not_evidence():
    partial = list(GOOD)
    for i in (3, 9, 15):
        partial[i] = None               # gaps: nothing to compare
    assert la.misplaced(LINES, partial, "el") == {}


def test_answer_written_twice_is_found():
    dup = list(GOOD)
    dup[15] = GOOD[17]
    assert la.misplaced(LINES, dup, "el") == {15: {"belongs_to": 17, "evidence": 0.0, "duplicate": True}}


def test_reply_that_skipped_a_line_is_repaired():
    order = list(range(1, len(LINES) + 1))
    reply = {n: (GOOD[n - 1] if n < 6 else GOOD[n]) for n in order[:-1]}   # line 6 skipped, numbering went on
    fixed, summary = la.repair_reply(order, reply, {n: LINES[n - 1] for n in order}, 0, "el")
    assert summary["from"] == 6 and summary["gap"] == 1 and summary["moved"] == 18
    assert all(fixed[n] == GOOD[n - 1] for n in fixed)
    assert set(order) - set(fixed) == {6}   # asked again


def test_complete_reply_is_untouched():
    order = list(range(1, len(LINES) + 1))
    reply = {n: GOOD[n - 1] for n in order}
    assert la.repair_reply(order, reply, {n: LINES[n - 1] for n in order}, 0, "el") == (reply, None)


def test_sentence_ends():
    assert la.complete_sentence("He never came.")
    assert not la.complete_sentence("I was going to...")
    assert not la.complete_sentence("and then")


def test_reply_with_blank_trailing_marker_is_repaired_identically():
    order = list(range(1, len(LINES) + 1))
    sources = {n: LINES[n - 1] for n in order}
    reply_no_blank = {n: (GOOD[n - 1] if n < 6 else GOOD[n]) for n in order[:-1]}
    reply_with_blank = {**reply_no_blank, order[-1]: ""}

    fixed_no_blank, summary_no_blank = la.repair_reply(order, reply_no_blank, sources, 0, "el")
    fixed_with_blank, summary_with_blank = la.repair_reply(order, reply_with_blank, sources, 0, "el")

    assert summary_with_blank is not None
    assert summary_with_blank == summary_no_blank
    assert summary_with_blank["gap"] == 1
    assert summary_with_blank["from"] == 6
    assert summary_with_blank["moved"] == 18
    assert summary_with_blank["dropped"] == 0
    assert summary_with_blank["dropped_ids"] == []
    assert fixed_with_blank == fixed_no_blank
    assert set(order) - set(fixed_with_blank) == {6}


def test_repair_reply_exposes_dropped_ids_for_intermediate_evidence(monkeypatch):
    order = list(range(1, 8))
    sources = {n: LINES[n - 1] for n in order}
    reply = {n: GOOD[n - 1] for n in order[:-1]}
    monkeypatch.setattr(
        la,
        "realign",
        lambda *a, **k: {"slipped": {4: 5, 5: 6, 6: 7}, "unsure": [3], "evidence": 12.0},
    )

    fixed, summary = la.repair_reply(order, reply, sources, 0, "el")
    assert summary is not None
    assert summary["moved"] == 0
    assert summary["dropped"] == 4
    assert summary["dropped_ids"] == [3, 4, 5, 6]
    assert set(fixed) == {1, 2}


def test_repair_reply_exposes_dropped_ids_for_unsure_and_clashed_targets(monkeypatch):
    order = list(range(1, 7))
    sources = {n: LINES[n - 1] for n in order}
    reply = {n: GOOD[n - 1] for n in order}
    # gap=-1 (extra=1): line 4 wants to move onto 3 (clashes with out[3]), line 5 moves cleanly onto 4, line 2 is unsure
    monkeypatch.setattr(
        la,
        "realign",
        lambda *a, **k: {"slipped": {4: 3, 5: 4}, "unsure": [2], "evidence": 25.0},
    )

    fixed, summary = la.repair_reply(order, reply, sources, 1, "el")
    assert summary is not None
    assert summary["moved"] == 1
    assert summary["dropped"] == 2
    assert summary["dropped_ids"] == [2, 3]
    assert fixed[4] == reply[5]
    assert 2 not in fixed and 3 not in fixed


def test_repair_reply_skips_unsure_slipped_cues_and_records_dropped_targets(monkeypatch):
    order = list(range(1, 17))
    sources = {n: LINES[n - 1] for n in order}
    reply = {n: GOOD[n - 1] for n in order[:-2]}  # gap=2 (two lines skipped)
    # Multi-skip: cues 5..13 shifted by +1 (12 moves onto 13, 13 is unsure targeting 14), cue 14 shifted by +2 onto 16
    slipped = {**{n: n + 1 for n in range(5, 14)}, 14: 16}
    monkeypatch.setattr(
        la,
        "realign",
        lambda *a, **k: {
            "slipped": slipped,
            "unsure": [4, 13],
            "evidence": 35.0,
        },
    )

    fixed, summary = la.repair_reply(order, reply, sources, 0, "el")
    assert summary is not None
    assert summary["moved"] == len(slipped) - 1
    assert summary["dropped"] == 2
    assert summary["dropped_ids"] == [4, 14]
    assert fixed[13] == reply[12]
    assert fixed[16] == reply[14]
    assert 4 not in fixed
    assert 14 not in fixed


def test_repair_reply_unsure_slipped_cue_does_not_clash_with_confident_slot(monkeypatch):
    order = list(range(1, 8))
    sources = {n: LINES[n - 1] for n in order}
    reply = {n: GOOD[n - 1] for n in order}
    # gap=-2 (extra=2): cue 5 is unsure and targets 4 (already occupied by confident out[4]),
    # cue 6 moves confidently onto 5, cue 7 moves confidently onto 6.
    monkeypatch.setattr(
        la,
        "realign",
        lambda *a, **k: {
            "slipped": {5: 4, 6: 5, 7: 6},
            "unsure": [5],
            "evidence": 30.0,
        },
    )

    fixed, summary = la.repair_reply(order, reply, sources, 2, "el")
    assert summary is not None
    assert summary["moved"] == 2
    assert summary["dropped"] == 0
    assert summary["dropped_ids"] == []
    assert fixed[4] == reply[4]
    assert fixed[5] == reply[6]
    assert fixed[6] == reply[7]


def test_repair_reply_two_skip_end_to_end_skips_overlapping_unsure_cue():
    order = list(range(1, len(LINES) + 1))
    sources = {n: LINES[n - 1] for n in order}
    reply = {}
    src_idx = 0
    for n in order:
        while src_idx + 1 in (5, 15):
            src_idx += 1
        if src_idx >= len(GOOD):
            break
        reply[n] = GOOD[src_idx]
        src_idx += 1
    # Make boundary cues before the two skips ambiguous so realign flags an unsure cue that also slipped
    reply[4] = "Ελ: Εντάξει."
    reply[13] = "Ελ: Ανοίξτε."

    model = la.default_model()
    src_sig = {n: la.signature(sources[n]) for n in order}
    ans_sig = {n: la.signature(reply[n], True, True) for n in reply}
    res = la.realign(order, ans_sig, src_sig, 2, model)
    overlap = set(res["slipped"]) & set(res["unsure"])
    assert overlap, "expected two-skip dialogue to produce overlap between slipped and unsure"
    assert res["evidence"] >= la.REALIGN_EVIDENCE

    fixed, summary = la.repair_reply(order, reply, sources, 0, "el", model=model)
    assert summary is not None
    for n in overlap:
        target = res["slipped"][n]
        assert target not in fixed
        assert target in summary["dropped_ids"]
        assert fixed.get(target) != reply[n]
    assert summary["dropped"] == len(summary["dropped_ids"])
    assert summary["moved"] == len(res["slipped"]) - len(overlap)


def _mixed_units():
    from services import agent_workspace as aw

    specs = [
        (1, "dialogue", "Where were you last night?"),
        (2, "sign", "{\\an8}CHAPTER 1"),
        (3, "dialogue", "I was at the station, waiting for Johnny."),
        (4, "dialogue", "He never came!"),
        (5, "sign", "{\\an8}TOKYO CENTRAL STATION — PLATFORM 9"),
        (6, "dialogue", "Did he answer your 3 calls?"),
        (7, "dialogue", "No."),
        (8, "dialogue", "Your friend Johnny Walker is in the hospital on Route 66."),
        (9, "sign", "{\\an8}CITY HOSPITAL"),
        (10, "dialogue", "Is he alive?"),
    ]
    return [aw.Unit(id=uid, kind=kind, text=text, start_ms=uid * 2000, end_ms=uid * 2000 + 1500)
            for uid, kind, text in specs]


def _mixed_sign_heavy_units():
    from services import agent_workspace as aw

    specs = [
        (1, "dialogue", "Where were you last night?"),
        (2, "sign", "{\\an8}CHAPTER 1: THE ARRIVAL"),
        (3, "dialogue", "I was at the station, waiting for Johnny."),
        (4, "sign", "{\\an8}9:00 PM"),
        (5, "dialogue", "He never came!"),
        (6, "sign", "{\\an8}TOKYO CENTRAL STATION — PLATFORM 9 EXPRESS!"),
        (7, "dialogue", "Did he answer your 3 calls?"),
        (8, "sign", "{\\an8}EXIT 4"),
        (9, "sign", "{\\an8}EMERGENCY ENTRANCE — ROUTE 66 GENERAL HOSPITAL"),
        (10, "sign", "{\\an8}ROOM 302?"),
        (11, "sign", "{\\an8}RESTRICTED AREA: STAFF ONLY!"),
    ]
    return [aw.Unit(id=uid, kind=kind, text=text, start_ms=uid * 2000, end_ms=uid * 2000 + 1500)
            for uid, kind, text in specs]


def test_split_prompt_sections_matches_line_block_order():
    import re
    from services import agent_prompts as ap

    units = _mixed_units()
    dialogue, signs = ap.split_prompt_sections(units)
    assert [u.id for u in dialogue] == [1, 3, 4, 6, 7, 8, 10]
    assert [u.id for u in signs] == [2, 5, 9]

    rendered = ap._line_block(units)
    emitted_ids = [int(m.group(1)) for ln in rendered if (m := re.match(r"^(\d+)\| ", ln))]
    assert emitted_ids == [u.id for u in dialogue] + [u.id for u in signs]


def test_mixed_chunk_cross_section_slip_recovers_in_prompt_order():
    from services import agent_prompts as ap
    from services.runner.episode import EpisodeMixin

    units = _mixed_units()
    sources = {u.id: u.text for u in units}
    good = {u.id: f"Ελ: {u.text}" for u in units}
    dialogue, signs = ap.split_prompt_sections(units)
    prompt_order = [u.id for u in dialogue] + [u.id for u in signs]

    # Model skips prompt position 1 (dialogue cue 3), shifts all later dialogue + sign answers by +1, omits last sign (9)
    reply = {prompt_order[0]: good[prompt_order[0]]}
    for pos in range(1, len(prompt_order) - 1):
        reply[prompt_order[pos]] = good[prompt_order[pos + 1]]

    # Chronological order misses the slip because chronological last cue (10) is answered
    chrono_fixed, chrono_slip = la.repair_reply([u.id for u in units], reply, sources, 0, "el")
    assert chrono_slip is None
    assert chrono_fixed == reply

    # Prompt-order helper recovers all 9 shifted/kept lines
    fixed, slips, dropped = EpisodeMixin._repair_reply_in_prompt_order(units, reply, 0, "el")
    assert len(slips) == 1
    assert slips[0]["gap"] == 1
    assert slips[0]["from"] == 3
    assert len(fixed) == 9
    assert all(fixed[uid] == good[uid] for uid in fixed)
    assert set(sources) - set(fixed) == {3}
    assert 3 in dropped


def test_mixed_chunk_dialogue_only_slip_repairs_dialogue_and_keeps_signs_intact():
    from services import agent_prompts as ap
    from services.runner.episode import EpisodeMixin

    units = _mixed_units()
    sources = {u.id: u.text for u in units}
    good = {u.id: f"Ελ: {u.text}" for u in units}
    dialogue, signs = ap.split_prompt_sections(units)
    dialogue_ids = [u.id for u in dialogue]
    sign_ids = [u.id for u in signs]

    # Dialogue skips cue 3, shifts remaining dialogue lines leaving final dialogue cue (10) unanswered; signs are intact
    reply = {dialogue_ids[0]: good[dialogue_ids[0]]}
    for pos in range(1, len(dialogue_ids) - 1):
        reply[dialogue_ids[pos]] = good[dialogue_ids[pos + 1]]
    for uid in sign_ids:
        reply[uid] = good[uid]

    # Full prompt-order pass returns None because the final prompt cue (sign 9) is answered
    assert la.repair_reply(dialogue_ids + sign_ids, reply, sources, 0, "el") == (reply, None)

    # Section-aware prompt-order alignment recovers all 6 dialogue answers and leaves all 3 signs untouched
    fixed, slips, dropped = EpisodeMixin._repair_reply_in_prompt_order(units, reply, 0, "el")
    assert len(slips) == 1
    assert slips[0]["from"] == 3
    assert slips[0]["gap"] == 1
    for uid in sign_ids:
        assert fixed[uid] == good[uid]
        assert uid not in dropped
    repaired_dialogue = {uid: fixed[uid] for uid in dialogue_ids if uid in fixed}
    assert len(repaired_dialogue) == 6
    assert all(repaired_dialogue[uid] == good[uid] for uid in repaired_dialogue)
    assert set(dialogue_ids) - set(repaired_dialogue) == {3}
    assert 3 in dropped


def test_mixed_chunk_sign_only_slip_repairs_signs_and_keeps_dialogue_intact():
    from services import agent_prompts as ap
    from services.runner.episode import EpisodeMixin

    units = _mixed_sign_heavy_units()
    good = {u.id: f"Ελ: {u.text}" for u in units}
    dialogue, signs = ap.split_prompt_sections(units)
    dialogue_ids = [u.id for u in dialogue]
    sign_ids = [u.id for u in signs]

    # All dialogue lines are intact; sign section skips sign_ids[1] (cue 4), shifting later signs and omitting sign_ids[-1]
    reply = {uid: good[uid] for uid in dialogue_ids}
    reply[sign_ids[0]] = good[sign_ids[0]]
    for pos in range(1, len(sign_ids) - 1):
        reply[sign_ids[pos]] = good[sign_ids[pos + 1]]

    fixed, slips, dropped = EpisodeMixin._repair_reply_in_prompt_order(units, reply, 0, "el")
    assert len(slips) == 1
    assert slips[0]["from"] == sign_ids[1]
    assert slips[0]["gap"] == 1
    for uid in dialogue_ids:
        assert fixed[uid] == good[uid]
        assert uid not in dropped
    repaired_signs = {uid: fixed[uid] for uid in sign_ids if uid in fixed}
    assert len(repaired_signs) == len(sign_ids) - 1
    assert all(repaired_signs[uid] == good[uid] for uid in repaired_signs)
    assert set(sign_ids) - set(repaired_signs) == {sign_ids[1]}
    assert sign_ids[1] in dropped


def test_mixed_chunk_clean_reply_is_untouched():
    from services.runner.episode import EpisodeMixin

    units = _mixed_units()
    good = {u.id: f"Ελ: {u.text}" for u in units}

    fixed, slips, dropped = EpisodeMixin._repair_reply_in_prompt_order(units, good, 0, "el")
    assert fixed == good
    assert slips == []
    assert dropped == set()


def test_mixed_chunk_section_passes_do_not_double_count_extra(monkeypatch):
    from services.runner.episode import EpisodeMixin

    units = _mixed_units()
    good = {u.id: f"Ελ: {u.text}" for u in units}
    seen_calls = []

    def fake_repair_reply(order, updates, sources, extra, target_code="el", model=None):
        seen_calls.append((list(order), extra))
        if len(seen_calls) == 1:
            return updates, None  # full prompt-order pass finds no slip
        if len(seen_calls) == 2:
            # Dialogue section consumes extra=1 via a negative-gap slip
            repaired = {n: v for n, v in updates.items() if n != 3}
            return repaired, {"from": 3, "gap": -1, "moved": 1, "dropped": 1, "dropped_ids": [3], "evidence": 25.0}
        return updates, None

    monkeypatch.setattr(la, "repair_reply", fake_repair_reply)
    fixed, slips, dropped = EpisodeMixin._repair_reply_in_prompt_order(units, good, 1, "el")

    assert len(seen_calls) == 3
    assert seen_calls[0][1] == 1  # full pass gets extra=1
    assert seen_calls[1][1] == 1  # dialogue pass gets extra=1
    assert seen_calls[2][1] == 0  # sign pass gets extra=0 because dialogue consumed it
    assert len(slips) == 1
    assert dropped == {3}
    assert all(fixed[uid] == good[uid] for uid in (2, 5, 9))


def test_greek_alias_resolution_and_question_marks():
    for code in ("el", "ell", "gre", "grk", "el-GR", "el_GR", "Greek"):
        assert la._greek(code) is True, code
    for code in ("en", "es", "fr", "ja", "zh-Hans", "th", ""):
        assert la._greek(code) is False, code

    shifted = list(GOOD)
    for i in range(8, 18):
        shifted[i] = GOOD[i + 1]
    for alias in ("ell", "gre", "grk", "el-GR"):
        found = la.misplaced(LINES, shifted, alias)
        assert sorted(found) == list(range(8, 18))


def test_non_space_delimited_duplicate_detection_cjk_and_thai():
    # Japanese: no spaces between words — character bigrams detect a duplicated long line
    ja_good = [
        "昨夜どこにいたの？", "駅でジョニーを待っていた。", "彼は来なかった。",
        "彼らしくないよ！", "知ってる。三回電話したんだ。", "出た？", "いいえ。",
        "9時に彼の家へ行こう。", "遅いよ。朝まで待とう、いい？", "わかった、でも寝ないよ。",
        "私も寝ない！", "見て！誰かドアにいる。", "誰だ？", "警察だ。開けろ！",
        "午前3時に何の用だ？", "君の友人ジョニー・ウォーカーが病院にいる。",
        "生きてる？", "はい。ルート66で車に跳ねられましたが、命に別状はありません。",
        "ああ、よかった！", "会える？", "明日。面会時間は10時からだ。",
        "ありがとう、警官。", "少し寝なよ。", "おやすみ。",
    ]
    assert la.misplaced(LINES, ja_good, "ja") == {}
    ja_dup = list(ja_good)
    ja_dup[15] = ja_good[17]
    found_ja = la.misplaced(LINES, ja_dup, "ja")
    assert 15 in found_ja and found_ja[15]["belongs_to"] == 17 and found_ja[15].get("duplicate") is True

    # Thai: non-space-delimited script duplicate detection
    th_good = [
        "เมื่อคืนคุณอยู่ที่ไหน?", "ฉันรอจอห์นนี่อยู่ที่สถานีรถไฟ", "เขาไม่มาเลย",
        "ไม่ใช่นิสัยเขาเลย!", "รู้แล้ว ฉันโทรหาเขาสามครั้งแล้ว", "เขารับสายไหม?", "ไม่",
        "เราควรไปบ้านเขาตอน 9 โมง", "ดึกแล้ว รอจนเช้าเถอะนะ โอเคไหม?", "ก็ได้ แต่ฉันไม่นอนหรอก",
        "ฉันก็ไม่นอนเหมือนกัน!", "ดูสิ! มีคนอยู่ที่ประตู", "ใครน่ะ?", "ตำรวจ เปิดประตู!",
        "ตี 3 แบบนี้พวกคุณต้องการอะไร?", "เพื่อนของคุณจอห์นนี่วอล์กเกอร์อยู่ที่โรงพยาบาล",
        "เขายังมีชีวิตอยู่ไหม?", "ใช่. เขาถูกรถชนบนถนนสาย 66 แต่เขาจะรอดชีวิตแน่นอน.",
        "โอ้ ขอบคุณพระเจ้า!", "เราไปเยี่ยมเขาได้ไหม?", "พรุ่งนี้ เวลาเยี่ยมเริ่มตอน 10 โมง",
        "ขอบคุณครับเจ้าหน้าที่", "ไปนอนพักเถอะ", "ราตรีสวัสดิ์",
    ]
    assert la.misplaced(LINES, th_good, "th") == {}
    th_dup = list(th_good)
    th_dup[15] = th_good[17]
    found_th = la.misplaced(LINES, th_dup, "th")
    assert 15 in found_th and found_th[15]["belongs_to"] == 17 and found_th[15].get("duplicate") is True


def test_leading_dash_feature_formula_preserved():
    # Opus guardrail: do NOT alter L124 leading-dash feature formula without refitting weights
    assert la.signature("Hello").star == 0
    assert la.signature("- Hello").star == 2
    assert la.signature("- Hello\n- Bye").star == 2




