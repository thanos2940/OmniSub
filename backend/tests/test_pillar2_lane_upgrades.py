"""
Pillar 2: subtitle quality across the lanes
===========================================
P2-1 deterministic final pass + reviewer gate, P2-3 one retry for a shifted reply, P2-4 context-first gap repair,
P2-7 lyrics, plan version and speakers, P2-8 style preferences, P2-9 speaker breaks and layer copies in the
retranslation lanes, P2-10 what the project bootstrap samples. No network: every model reply is scripted.
"""

import asyncio
import json

import pytest

from services import agent_prompts as ap
from services import agent_workspace as aw
from services.translation import atomic_runner, batch_runner, line_recovery
from services.translation.cue_dedup import cue_speaker, layer_duplicates, plan_episode_cues
from services.translation.shift_check import SHIFT_ISSUE, STRICT_ALIGNMENT_NOTE, retry_is_better, shifted_rows
from services.unit_finalizer import LEAK_ISSUE, finalize_units, flag_cue
from utils import qc_funnel, storage
from utils.cue_breaks import escape_cue_breaks, restore_cue_breaks
from utils.jobs_manager import JobStatus, jobs
from utils.rate_limiter import DailyLimitExhausted, no_op_rate_limiter

GLOSSARY = {"terms": [
    {"term": "Eren", "translation": "Έρεν", "type": "character"},
    {"term": "Survey Corps", "translation": "Σώμα Αναγνώρισης", "type": "organization"},
]}

EN = [
    "Where were you last night?", "I was at the station, waiting for Johnny.", "He never came.",
    "That's not like him at all!", "I know. I called him three times.", "Did he answer?", "No.",
    "We should go to his place at 9.", "It's late. Let's wait until morning, okay?", "Fine, but I'm not sleeping.",
    "Neither am I!", "Look! There's someone at the door.", "Who is it?", "Police. Open up!",
    "What do you want from us at 3 in the morning?", "Your friend Johnny Walker is in the hospital.",
    "Is he alive?", "Yes. He was hit by a car on Route 66, but he'll live.", "Oh, thank God!", "Can we see him?",
    "Tomorrow. Visiting hours start at 10.", "Thank you, officer.", "Get some sleep.", "Good night.",
]
EL = [
    "Πού ήσουν χθες το βράδυ;", "Ήμουν στον σταθμό και περίμενα τον Τζόνι.", "Δεν ήρθε ποτέ.",
    "Δεν το συνηθίζει καθόλου αυτό!", "Το ξέρω. Τον πήρα τρεις φορές.", "Απάντησε;", "Όχι.",
    "Να πάμε στο σπίτι του στις 9.", "Είναι αργά. Ας περιμένουμε ως το πρωί, εντάξει;", "Καλά, αλλά δεν θα κοιμηθώ.",
    "Ούτε κι εγώ!", "Κοίτα! Κάποιος είναι στην πόρτα.", "Ποιος είναι;", "Αστυνομία. Ανοίξτε!",
    "Τι θέλετε από εμάς στις 3 το πρωί;", "Ο φίλος σας ο Τζόνι Γουόκερ είναι στο νοσοκομείο.",
    "Ζει;", "Ναι. Τον χτύπησε αμάξι στη Διαδρομή 66, αλλά θα ζήσει.", "Δόξα τω Θεώ!", "Μπορούμε να τον δούμε;",
    "Αύριο. Το επισκεπτήριο αρχίζει στις 10.", "Σας ευχαριστώ, κύριε αστυνόμε.", "Κοιμηθείτε λίγο.", "Καληνύχτα.",
]
SHIFTED = EL[:8] + EL[9:19] + EL[18:]      # lines 9-18 carry the translation of the next line


def _cue(i, text, el="", *, ass=None, start=None, **extra):
    start = 2 * i if start is None else start
    row = {"id": str(i + 1), "index": i + 1, "original": text, "translated": el,
           "translations": {"el": el} if el else {},
           "timecode": f"00:{start // 60:02d}:{start % 60:02d},000 --> 00:{start // 60:02d}:{start % 60:02d},900", **extra}
    if ass is not None:
        row["_ass"] = {"start_ms": start * 1000, "end_ms": start * 1000 + 900, "translatable": True, **ass}
    return row


def _numbered(texts):
    return "\n".join(f"{n}| {t}" for n, t in enumerate(texts, start=1))


# ---------------------------------------------------------------- P2-1

class TestFinalizeUnits:
    def test_repairs_and_is_idempotent(self):
        sources = {1: "Eren joined the Survey Corps.", 2: "Good morning."}
        texts = {1: "Ο Ερέν μπήκε στο Survey Corps.", 2: "Kαλημέρα."}        # wrong accent, English term, Latin K
        out, issues = finalize_units(sources, texts, "el", "Greek", glossary=GLOSSARY)
        assert out == {1: "Ο Έρεν μπήκε στο Σώμα Αναγνώρισης.", 2: "Καλημέρα."}
        assert issues == {}
        assert finalize_units(sources, out, "el", "Greek", glossary=GLOSSARY) == (out, {})

    def test_known_good_text_is_untouched(self):
        sources, texts = dict(enumerate(EN)), dict(enumerate(EL))
        texts[100], sources[100] = "- Ναι.\n- <i>Όχι.</i>", "- Yes.\n- <i>No.</i>"
        assert finalize_units(sources, texts, "el", "Greek", glossary=GLOSSARY)[0] == texts

    def test_what_is_left_is_an_issue_not_an_edit(self):
        out, issues = finalize_units({1: "<i>Who are you?</i>", 2: "Run!"}, {1: "Ποιος είσαι;", 2: "Run!"}, "el", "Greek")
        assert out == {1: "Ποιος είσαι;", 2: "Run!"}
        assert set(issues) == {1, 2}

    def test_blank_stays_blank_without_an_issue(self):
        assert finalize_units({1: "Run!"}, {1: ""}, "el") == ({1: ""}, {})

    def test_japanese_accents_only_in_japanese_works(self):
        sources, texts = {1: "Tanjiro!"}, {1: "Ταντζίρο!"}
        assert finalize_units(sources, texts, "el", japanese_work=True)[0] == {1: "Τάντζιρο!"}
        assert finalize_units(sources, texts, "el", japanese_work=False)[0] == texts

    def test_other_languages_get_no_greek_edits(self):
        texts = {1: "Eren se unió.", 2: "¿Dónde?"}
        assert finalize_units({1: "Eren joined.", 2: "Where?"}, texts, "es", "Spanish")[0] == texts

    def test_flags_join_and_clear(self):
        cue = {"review_issues": "from the reviewer", "needs_review": True}
        _, issues = finalize_units({1: "<i>Who?</i>"}, {1: "Ποιος;"}, "el")
        flag_cue(cue, issues[1])
        flag_cue(cue, issues[1])
        assert cue["review_issues"].startswith("from the reviewer | ") and cue["review_issues"].count(issues[1][0]) == 1
        flag_cue(cue, [])                                                    # fixed: only the other note stays
        assert cue["review_issues"] == "from the reviewer" and cue["needs_review"]
        clean = {}
        flag_cue(clean, [])
        assert clean == {}
        flag_cue(clean, [LEAK_ISSUE])
        assert clean["needs_review"]


class TestReviewerGate:
    def test_a_rewrite_with_new_failures_is_reported(self):
        check = qc_funnel.build_validation_kwargs(GLOSSARY, "el")
        new = lambda src, before, after: qc_funnel.new_validator_issues(src, before, after, "el", **check)
        assert new("<i>Who are you?</i>", "<i>Ποιος είσαι;</i>", "Ποια είσαι;")             # lost its tags
        assert new("Come here right now.", "Έλα εδώ τώρα.", "Come here right now.")        # back to English
        assert not new("<i>Who are you?</i>", "<i>Ποιος είσαι;</i>", "<i>Ποια είσαι;</i>")
        assert not new("<i>Who?</i>", "Ποιος;", "Ποια;")                                   # was already wrong

    def test_glossary_warnings_are_shown_to_the_agent(self):
        units = [aw.Unit(id=1, kind="dialogue", text="Eren left.", cues=[0])]
        report = aw.validate(units, {1: "Έφυγε."}, "el", glossary=GLOSSARY, target_language="Greek")
        assert report["ok"] and report["glossary_warnings"]
        assert "Eren" in aw.describe_advisories(report, units) and "Έρεν" in aw.describe_advisories(report, units)


# ---------------------------------------------------------------- P2-3 / P2-4 / P2-8 through the atomic runner

CONFIG = {
    "tm_enabled": False, "episode_summaries_enabled": False, "intra_episode_reconcile_enabled": False,
    "conformance_enabled": False, "condense_enabled": False, "enable_reviewer": False,
    "character_profiles_enabled": False, "glossary_enforce_enabled": True, "repair_pass_enabled": True,
    "new_terms_suggest_enabled": False, "source_clean_enabled": False, "context_cache_enabled": False,
    "script_guard_enabled": False, "episode_request_mode": "scenes", "max_lines_per_scene": 50,
    "whole_episode_max_cues": 1200, "scene_lookahead_lines": 0, "incremental_save_throttle_seconds": 0,
    "sequential_scenes": False, "translation_engine": "model", "second_engine": "off",
}


@pytest.fixture
def episode(monkeypatch):
    """``run(rows, reply, **config)``: translate an episode with ``reply(prompt, call number, kwargs)`` as the model."""
    monkeypatch.setattr("utils.structured_output.use_structured_output", lambda *_a, **_k: False)

    def run(rows, reply, meta=None, **config):
        storage.create_project("P2", {"target_language": "Greek", "settings": {"translation_model": "gemini-flash-lite-latest"},
                                      **(meta or {})})
        storage.save_episode("P2", "E01", rows, {"arr_media_path": None})
        calls = []

        async def generate(model_name=None, prompt="", **kwargs):
            calls.append({"prompt": prompt, **kwargs})
            answer = reply(prompt, len(calls), kwargs)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        monkeypatch.setattr("adk_agents.llm_factory.generate", generate)
        jobs["p2"] = JobStatus(id="p2", status="running", progress=0.0, message="", logs=[])
        ok = asyncio.run(atomic_runner._translate_episode_atomic(
            job_id="p2", project_name="P2", episode_name="E01", target_lang="Greek", shared_agent=None,
            rate_limiter=no_op_rate_limiter, semaphore=asyncio.Semaphore(2), global_config={**CONFIG, **config},
            total_episodes=1, episode_idx=0, start_progress=0.0, model_name="gemini-flash-lite-latest"))
        saved = storage.load_episode("P2", "E01")
        return ok, saved["data"], calls, saved.get("metadata") or storage.load_episode_metadata("P2", "E01")
    return run


def _dialogue():
    return [_cue(i, text) for i, text in enumerate(EN)]


def _shift_flags(rows):
    return [i for i, r in enumerate(rows) if SHIFT_ISSUE in (r.get("review_issues") or "")]


class TestShiftRetry:
    def test_check(self):
        rows = _dialogue()
        everything = range(len(rows))
        assert shifted_rows(rows, everything, dict(enumerate(EL)), "el") == []
        assert shifted_rows(rows, everything, dict(enumerate(SHIFTED)), "el")
        signs = [_cue(i, t, ass={"kind": "sign"}) for i, t in enumerate(EN)]
        assert shifted_rows(signs, everything, dict(enumerate(SHIFTED)), "el") == []
        assert not retry_is_better({1: "α", 2: "β"}, {1: "α", 2: "β"}, [1])
        assert not retry_is_better({1: "α", 2: "β"}, {1: "α"}, [])
        assert retry_is_better({1: "α", 2: "β"}, {1: "α", 2: "γ"}, [])

    @pytest.mark.parametrize("mode", ["whole", "scenes"])
    def test_a_good_reply_is_not_asked_twice(self, episode, mode):
        ok, rows, calls, _ = episode(_dialogue(), lambda *_: _numbered(EL), episode_request_mode=mode)
        assert ok and len(calls) == 1 and [r["translated"] for r in rows] == EL and not _shift_flags(rows)

    @pytest.mark.parametrize("mode", ["whole", "scenes"])
    def test_one_retry_replaces_a_shifted_reply(self, episode, mode):
        ok, rows, calls, _ = episode(_dialogue(), lambda _p, n, _k: _numbered(SHIFTED if n == 1 else EL),
                                     episode_request_mode=mode, repair_pass_enabled=False)
        assert ok and len(calls) == 2
        assert [r["translated"] for r in rows] == EL and not _shift_flags(rows)
        if mode == "scenes":
            assert STRICT_ALIGNMENT_NOTE in calls[1]["prompt"] and STRICT_ALIGNMENT_NOTE not in calls[0]["prompt"]

    @pytest.mark.parametrize("mode", ["whole", "scenes"])
    @pytest.mark.parametrize("second", ["shifted", "short", "error", "daily"])
    def test_a_retry_that_does_not_help_keeps_the_first_reply(self, episode, mode, second):
        answers = {"shifted": _numbered(SHIFTED), "short": _numbered(EL[:6]), "error": RuntimeError("503"),
                   "daily": DailyLimitExhausted(20, 20)}
        ok, rows, calls, _ = episode(_dialogue(), lambda _p, n, _k: _numbered(SHIFTED) if n == 1 else answers[second],
                                     episode_request_mode=mode, repair_pass_enabled=False)
        assert ok, jobs["p2"].logs
        assert len(calls) == 2                                               # once, never a loop
        assert [r["translated"] for r in rows] == SHIFTED
        flagged = _shift_flags(rows)
        assert flagged and set(flagged) <= set(range(7, 19)) and all(rows[i]["needs_review"] for i in flagged)
        assert [r["original"] for r in rows] == EN                           # the source never changes


class TestGapsAndRepair:
    def _gap_reply(self, seen, context_answer):
        def reply(prompt, n, _kwargs):
            if "[MISSING]" in prompt:
                seen.append("context")
                return context_answer
            if n == 1:
                return "\n".join(line for line in _numbered(EL).split("\n") if not line.startswith("5|"))
            seen.append("repair")
            return f"5| {EL[4]}\n1| {EL[4]}"
        return reply

    def test_context_comes_first_and_spares_the_repair(self, episode):
        seen = []
        ok, rows, _, _ = episode(_dialogue(), self._gap_reply(seen, f"1| {EL[4]}"), episode_request_mode="whole")
        assert ok and seen == ["context"] and rows[4]["translated"] == EL[4]

    def test_the_repair_takes_what_context_left(self, episode):
        seen = []
        ok, rows, _, _ = episode(_dialogue(), self._gap_reply(seen, ""), episode_request_mode="whole")
        assert ok and seen[:2] == ["context", "repair"] and rows[4]["translated"] == EL[4]

    def test_speaker_breaks_round_trip(self):
        source = "- Yes.\n- No."
        assert escape_cue_breaks(source) == "- Yes.\\n- No."
        assert restore_cue_breaks("- Ναι.\\n- Όχι.", source) == "- Ναι.\n- Όχι."
        assert restore_cue_breaks("- Ναι. - Όχι.", source) == "- Ναι.\n- Όχι."
        assert restore_cue_breaks("Ναι, όχι.", source) == "Ναι, όχι."
        assert restore_cue_breaks("Ναι - όχι.", "Yes - no.") == "Ναι - όχι."

    def test_repair_keeps_two_speakers_on_two_lines(self, monkeypatch):
        rows = [_cue(0, "- Yes.\n- No.", "- Yes.\n- No.")]
        prompts = []

        async def generate(model_name=None, prompt="", **_kwargs):
            prompts.append(prompt)
            return "1| - Ναι.\\n- Όχι."

        monkeypatch.setattr("adk_agents.llm_factory.generate", generate)
        fixed = asyncio.run(qc_funnel.run_repair_pass(
            rows, [{"index": 0, "issues": ["untranslated English"]}], "el", "Greek", "el", "gemini-x", no_op_rate_limiter))
        assert fixed == 1 and rows[0]["translated"] == "- Ναι.\n- Όχι."
        assert "- Yes.\\n- No." in prompts[0]

    def test_overflow_ranks_by_severity_and_flags_the_rest(self):
        rows = [_cue(i, f"<i>Good morning, friend {i}.</i>", f"Καλημέρα, φίλε {i}.") for i in range(45)]      # lost tags
        rows.append(_cue(45, "We have to leave this place now.", "We have to leave this place now."))        # English
        overflow = []
        tickets = qc_funnel.validate_lines(rows, "el", overflow=overflow)
        assert len(tickets) == 40 and 45 in {t["index"] for t in tickets}
        assert [t["index"] for t in tickets] == sorted(t["index"] for t in tickets)
        assert len(overflow) == 6
        assert {i for i, r in enumerate(rows) if r.get("needs_review")} == {t["index"] for t in overflow}

    @pytest.mark.parametrize("source, text, code, bad", [
        ("Run!", "Run!", "el", True), ("Nothing.", "Nothing.", "ru", True),
        ("Johnny!", "Johnny!", "el", False), ("NASA", "NASA", "el", False), ("42", "42", "el", False),
        ("Run!", "Τρέξε!", "el", False), ("Animal.", "Animal.", "es", False), ("Run!", "Run!", "es", False),
        ("We have to leave this place now.", "We have to leave this place now.", "es", True),
        ("We have to leave this place now.", "Tenemos que irnos de aquí ya.", "es", False),
    ])
    def test_left_in_english(self, source, text, code, bad):
        check = qc_funnel.build_validation_kwargs(GLOSSARY, code)
        assert bool(qc_funnel.validate_line(source, text, code, **check)) is bad


def test_glossary_accents_stage_runs_for_any_greek_target(episode):
    """P2-3, stage 1a4: also in a work that is not Japanese."""
    rows = [_cue(0, "Eren is here."), _cue(1, "Come in, please.")]
    ok, saved, _, meta = episode(rows, lambda *_: "1| Ο Ερέν είναι εδώ.\n2| Περάστε, παρακαλώ.",
                                 meta={"glossary": GLOSSARY, "origin_country": "US", "original_language": "en"})
    assert ok and saved[0]["translated"] == "Ο Έρεν είναι εδώ." and saved[1]["translated"] == "Περάστε, παρακαλώ."
    assert meta["qc_stages"]["glossary_tonos"] == "ok (1 adjusted)"


# ---------------------------------------------------------------- P2-7


class TestLyricsAndSpeakers:
    def _song_units(self):
        cues = [_cue(0, "Shine on, my star", ass={"kind": "lyrics"}),
                _cue(1, "We have to go.", ass={"style": "Default"}),
                _cue(2, "Shine on, my star", ass={"kind": "lyrics"}),
                _cue(3, "We have to go.", ass={"style": "Default"})]
        return cues, *aw.build_units(cues, "el")

    def test_lyrics_are_one_unit_per_text(self):
        _, units, stats = self._song_units()
        lyrics = [u for u in units if u.kind == "lyrics"]
        assert [u.cues for u in lyrics] == [[0, 2]] and stats["lyric_units"] == 1
        assert len([u for u in units if u.kind == "dialogue"]) == 2          # the same words later: another line
        assert aw.translation_gaps(stats) == {"dialogue": 3, "signs": 0, "total_lines": 3}

    def test_prompt_section_only_with_lyrics(self):
        _, units, _ = self._song_units()
        block = "\n".join(ap._line_block(units))
        assert "# Song lyrics (1)" in block and aw.LYRICS_HINT in block
        assert "Song lyrics" not in "\n".join(ap._line_block([u for u in units if u.kind == "dialogue"]))
        assert "SONG LYRICS" in aw.render_work_file(units, "T", "Greek")

    def test_stale_plan_is_not_current(self):
        assert aw.plan_is_current_version({"plan_version": aw.PLAN_VERSION})
        assert not aw.plan_is_current_version({"plan_version": aw.PLAN_VERSION - 1})
        assert not aw.plan_is_current_version({"version": aw.PLAN_VERSION - 1})
        assert not aw.plan_is_current_version({})

    def test_a_workspace_of_another_version_is_stale(self, tmp_path):
        from services.agent_task_service import AgentTaskService
        cues = [_cue(0, "Hello there."), _cue(1, "Who are you?")]
        storage.create_project("Plan", {"target_language": "Greek"})
        storage.save_episode("Plan", "E01", cues, {})
        units, _ = aw.build_units(cues, "el")[:2]
        plan = {"plan_version": aw.PLAN_VERSION, "units": [u.__dict__ for u in units],
                "source_fingerprint": aw.source_fingerprint(cues, units), "cue_count": len(cues)}
        service = AgentTaskService()
        service._read_manifest = lambda _folder: {"project_name": "Plan", "episode_name": "E01"}
        (tmp_path / aw.PLAN_FILE).write_text(json.dumps(plan), encoding="utf-8")
        assert service.workspace_current(tmp_path)
        (tmp_path / aw.PLAN_FILE).write_text(json.dumps({**plan, "plan_version": aw.PLAN_VERSION - 1}), encoding="utf-8")
        assert not service.workspace_current(tmp_path)

    @pytest.mark.parametrize("name", ["Default", "Sign", "Signs", "Caption", "Title", "Narrator", "Unknown", ""])
    def test_labels_are_not_speakers(self, name):
        assert cue_speaker(_cue(0, "Hello.", ass={"name": name})) == ""

    def test_speaker_is_part_of_the_dialogue_key(self):
        def plan(*names):
            rows = [_cue(i, "Right!", ass={"name": n}, start=5) for i, n in enumerate(names)]
            return plan_episode_cues(rows).representatives, layer_duplicates(rows, 0)
        assert plan("Tanjiro", " tanjiro ") == ([0], [1])
        assert plan("Tanjiro", "Nezuko") == ([0, 1], [])
        assert plan("Tanjiro", "") == ([0], [1])

    def test_real_speakers_reach_the_prompt(self, episode):
        rows = [_cue(0, "I'm tired.", ass={"name": "Nezuko"}), _cue(1, "Me too.", ass={"name": "Default"})]
        ok, saved, calls, _ = episode(rows, lambda *_: "1| Είμαι κουρασμένη.\n2| Κι εγώ.")
        assert ok and "1 Nezuko" in calls[0]["prompt"] and "Default" not in calls[0]["prompt"]
        assert saved[0]["translated"] == "Είμαι κουρασμένη."

    def test_srt_prompts_say_nothing_about_speakers(self, episode):
        _, _, calls, _ = episode([_cue(0, "I'm tired."), _cue(1, "Me too.")], lambda *_: "1| Κουράστηκα.\n2| Κι εγώ.")
        assert "speakers" not in calls[0]["prompt"]


# ---------------------------------------------------------------- P2-8

class TestStylePreferences:
    UNSET = [{}, {"settings": {}}, {"settings": {"formality_preference": "", "custom_translation_instructions": ""}}]
    SET = {"settings": {"formality_preference": "formal", "custom_translation_instructions": "Keep honorifics."}}

    @pytest.mark.parametrize("meta", UNSET)
    def test_unset_is_byte_identical(self, meta):
        from adk_agents.translator_agent import build_translator_instruction
        from utils.cache_manager import compute_fingerprint
        from utils.translation_rules import resolve_style_preferences
        style = resolve_style_preferences(meta)
        assert style == {}
        kw = dict(target_language="Greek", glossary=GLOSSARY, context_guide="Guide.", structured=True)
        assert build_translator_instruction(**kw, **style) == build_translator_instruction(
            **kw, formality_preference="", custom_instructions="")
        assert compute_fingerprint(GLOSSARY, "Guide.") == compute_fingerprint(
            GLOSSARY, "Guide.", formality_preference="", custom_instructions="")

    def test_set_reaches_the_prompt_and_the_fingerprint(self):
        from adk_agents.translator_agent import build_translator_instruction
        from services.prompt_assembler import compile_bible
        from utils.cache_manager import compute_fingerprint
        from utils.translation_rules import resolve_style_preferences
        style = resolve_style_preferences(self.SET)
        text = build_translator_instruction(target_language="Greek", glossary=None, context_guide="", **style)
        assert "Keep honorifics." in text
        assert compute_fingerprint(GLOSSARY, "") != compute_fingerprint(GLOSSARY, "", **style)
        bibles = [compile_bible("X", {"target_language": "Greek", "glossary": GLOSSARY, **m}, "gemini-flash-latest",
                                target_language="Greek") for m in ({}, self.SET)]
        assert "Keep honorifics." in bibles[1].system_instruction
        assert "Keep honorifics." not in bibles[0].system_instruction
        assert bibles[0].fingerprint != bibles[1].fingerprint

    def test_atomic_lane_sends_them(self, episode):
        _, _, calls, _ = episode([_cue(0, "I'm tired."), _cue(1, "Me too.")], lambda *_: "1| Κουράστηκα.\n2| Κι εγώ.",
                                 meta=self.SET)
        assert "Keep honorifics." in calls[0]["system_instruction"]


# ---------------------------------------------------------------- P2-9

class TestRetranslationLanes:
    def _minority(self, monkeypatch, rows, index, reply):
        storage.create_project("Fix", {"target_language": "Greek", "glossary": {"terms": []}})
        prompts = []

        async def generate(model_name=None, prompt="", **_kwargs):
            prompts.append(prompt)
            return reply

        monkeypatch.setattr("adk_agents.llm_factory.generate", generate)
        jobs["fix"] = JobStatus(id="fix", status="running", progress=0.0, message="", logs=[])
        count = asyncio.run(line_recovery._retranslate_minority_lines(
            "Fix", rows, [{"term": "gate", "canonical": "πύλη", "minority_lines": [{"index": index}]}],
            "el", "Greek", "fix", no_op_rate_limiter))
        return count, prompts[0]

    def test_two_speakers_keep_their_lines(self, monkeypatch):
        rows = [_cue(0, "- The gate?\n- Open it.", "- Η πόρτα;\n- Άνοιξέ την.")]
        count, prompt = self._minority(monkeypatch, rows, 0, "1| - Η πύλη;\\n- Άνοιξέ την.")
        assert count == 1 and rows[0]["translated"] == "- Η πύλη;\n- Άνοιξέ την."
        assert "- The gate?\\n- Open it." in prompt

    def test_only_layer_copies_follow(self, monkeypatch):
        old, new = "Η πόρτα άνοιξε.", "Η πύλη άνοιξε."
        rows = [_cue(0, "The gate opened.", old, ass={"layer": 0}, start=1),
                _cue(1, "The gate opened.", old, ass={"layer": 1}, start=1),
                _cue(2, "The gate opened.", old, ass={"layer": 0}, start=60)]
        count, _ = self._minority(monkeypatch, rows, 0, f"1| {new}")
        assert count == 1 and [r["translated"] for r in rows] == [new, new, old]

    def test_a_worse_rewrite_is_dropped(self, monkeypatch):
        rows = [_cue(0, "<i>The gate opened.</i>", "<i>Η πόρτα άνοιξε.</i>")]
        count, _ = self._minority(monkeypatch, rows, 0, "1| The gate opened.")
        assert count == 0 and rows[0]["translated"] == "<i>Η πόρτα άνοιξε.</i>"

    @pytest.mark.parametrize("lane", ["targeted", "comparison"])
    def test_batch_lanes_finalize_and_keep_breaks(self, monkeypatch, lane):
        rows = [_cue(0, "- Eren?\n- Gone.", "- Παλιό;\n- Παλιό.", ass={"layer": 0}, start=1),
                _cue(1, "- Eren?\n- Gone.", "- Παλιό;\n- Παλιό.", ass={"layer": 1}, start=1),
                _cue(2, "<i>Eren left.</i>", "<i>Παλιό.</i>", ass={"layer": 0}, start=9)]
        storage.create_project("Batch", {"target_language": "Greek", "glossary": GLOSSARY})
        storage.save_episode("Batch", "E01", rows, {"translated": True})
        storage.save_global_config({**(storage.load_global_config() or {}), "context_cache_enabled": False,
                                    "tm_enabled": False, "character_profiles_enabled": False})
        monkeypatch.setattr("utils.structured_output.use_structured_output", lambda *_a, **_k: False)
        prompts = []

        async def generate(req, **_kwargs):
            prompts.append(req.prompt)
            return "1| - Ο Ερέν;\\n- Έφυγε.\n2| Ο Ερέν έφυγε."

        monkeypatch.setattr(batch_runner, "_generate_retranslation_request", generate)
        monkeypatch.setattr("services.translation.export_formatter.auto_export_translated_subtitle", lambda *a, **k: None)
        jobs["b"] = JobStatus(id="b", status="running", progress=0.0, message="", logs=[])
        if lane == "targeted":
            asyncio.run(batch_runner._process_targeted_retranslation("b", "Batch", ["Eren"], "gemini-flash-latest"))
        else:
            asyncio.run(batch_runner._process_retranslation_for_comparison(
                "b", "Batch", "E01", "Greek", "gemini-flash-latest", "k", apply_in_place=True))
        assert jobs["b"].status == "completed", jobs["b"].message
        assert len(prompts) == 1 and "- Eren?\\n- Gone." in prompts[0]
        saved = storage.load_episode("Batch", "E01")["data"]
        assert [r["translated"] for r in saved] == ["- Ο Έρεν;\n- Έφυγε."] * 2 + ["Ο Έρεν έφυγε."]
        assert not saved[0].get("needs_review") and saved[2]["needs_review"]       # the third lost its italics


# ---------------------------------------------------------------- P2-10

def test_bootstrap_sample_skips_songs_and_names_speakers():
    from services.project_bootstrap import sample_dialogue
    rows = [_cue(0, "Shine on, my star", ass={"kind": "lyrics"}), _cue(1, "I won't lose!", ass={"name": "Tanjiro"}),
            _cue(2, "Let's go home.", ass={"name": "Default"}), _cue(3, "Tokyo Station", ass={"kind": "sign"})]
    storage.create_project("Boot", {"target_language": "Greek"})
    storage.save_episode("Boot", "E01", rows, {})
    lines, used = sample_dialogue("Boot")
    assert lines == ["Tanjiro: I won't lose!", "Let's go home."] and used == 1
