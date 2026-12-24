"""Efficiency + quality optimizations:

* batched intra-episode reconciliation (one call, never per-line)
* source-echo alignment guard (schema, parsing, verification filter, wiring)
"""

import pytest
from unittest.mock import patch

from utils.structured_output import (
    parse_structured,
    use_source_echo,
    VerifiedEpisodeTranslationResponse,
    SceneTranslationResponse,
)
from utils.alignment_audit import filter_by_source_echo
from services.prompt_assembler import Bible, assemble_episode_request
from services.translation_service import _retranslate_minority_lines


def _line(orig, trans):
    return {"original": orig, "translated": trans, "translations": {"el": trans}}


class _NoLimiter:
    async def acquire(self):
        return


# --- #1 batched reconciliation ------------------------------------------------

@pytest.mark.asyncio
async def test_reconcile_is_one_batched_call_for_all_drifting_lines():
    parsed = [
        _line("Take the sword, Rin", "Πάρε το σπαθί, Ριυ"),   # wrong rendering of Rin
        _line("Rin is here", "Η Ριν είναι εδώ"),
        _line("Goodbye Rin", "Αντίο Ριυ"),                    # wrong rendering of Rin
    ]
    drift = [{
        "term": "Rin",
        "canonical": "Ριν",
        "minority_lines": [
            {"index": 0, "original": parsed[0]["original"], "current_translation": parsed[0]["translated"]},
            {"index": 2, "original": parsed[2]["original"], "current_translation": parsed[2]["translated"]},
        ],
    }]

    calls = {"n": 0}

    async def fake_generate(model_name, prompt, **kwargs):
        calls["n"] += 1
        assert kwargs.get("role") == "reconciliation"
        # Both ticketed lines arrive in the SAME prompt as numbered items.
        assert "1|" in prompt and "2|" in prompt
        return "1| Πάρε το σπαθί, Ριν\n2| Αντίο Ριν"

    with patch("adk_agents.llm_factory.generate", fake_generate), \
         patch("utils.model_resolver.resolve_model", return_value="gemini-flash-lite-latest"), \
         patch("utils.storage.load_project_metadata", return_value={"target_language": "Greek"}), \
         patch("services.translation_service.update_job"):
        fixed = await _retranslate_minority_lines(
            "proj", parsed, drift, "el", "Greek", "job1", _NoLimiter())

    assert calls["n"] == 1   # ONE call for both lines, never one-per-line
    assert fixed == 2
    assert parsed[0]["translations"]["el"] == "Πάρε το σπαθί, Ριν"
    assert parsed[2]["translations"]["el"] == "Αντίο Ριν"


@pytest.mark.asyncio
async def test_reconcile_noop_when_no_drift():
    calls = {"n": 0}

    async def fake_generate(*a, **k):
        calls["n"] += 1
        return ""

    with patch("adk_agents.llm_factory.generate", fake_generate), \
         patch("services.translation_service.update_job"):
        fixed = await _retranslate_minority_lines(
            "proj", [_line("Hi", "Γεια")], [], "el", "Greek", "job1", _NoLimiter())

    assert fixed == 0
    assert calls["n"] == 0   # no drift → no call at all


# --- #4 source-echo guard: parsing --------------------------------------------

def test_parse_structured_captures_source_echo():
    text = '{"lines":[{"i":1,"s":"Take the sword","t":"Πάρε το σπαθί"}]}'
    res = parse_structured(text, expected_count=1)
    assert res[0]["index"] == 1
    assert res[0]["text"] == "Πάρε το σπαθί"
    assert res[0]["src_head"] == "Take the sword"


def test_parse_structured_without_echo_defaults_empty():
    text = '{"lines":[{"i":1,"t":"Πάρε το σπαθί"}]}'
    res = parse_structured(text, expected_count=1)
    assert res[0]["src_head"] == ""


# --- #4 source-echo guard: verification filter --------------------------------

def test_echo_filter_keeps_consistent_and_missing_echoes():
    items = [
        {"index": 1, "text": "A", "src_head": "Take the sword"},  # matches src[0]
        {"index": 2, "text": "B", "src_head": ""},                # no echo → kept
    ]
    src = ["Take the sword now", "Whatever line two is here"]
    kept, dropped = filter_by_source_echo(items, src)
    assert dropped == 0
    assert len(kept) == 2


def test_echo_filter_drops_when_echo_belongs_to_neighbour():
    # The model says it translated "By the river" but stamped index 1 (src[0]).
    items = [{"index": 1, "text": "A", "src_head": "By the river"}]
    src = ["Take the sword now", "By the river bank we sat"]
    kept, dropped = filter_by_source_echo(items, src)
    assert dropped == 1
    assert kept == []   # dropped → safe gap, repaired from its own source later


def test_echo_filter_keeps_when_echo_matches_nowhere():
    # A paraphrased / garbled echo that matches no line must NOT be dropped.
    items = [{"index": 1, "text": "A", "src_head": "zzz qqq wxyz"}]
    src = ["Take the sword now", "By the river bank we sat"]
    kept, dropped = filter_by_source_echo(items, src)
    assert dropped == 0
    assert len(kept) == 1


def test_echo_filter_keeps_aligned_ass_override_cue():
    # Long ASS override blocks must not crowd visible dialogue out of the 8-token window.
    src = [
        r"{\an8\pos(640,120)\fnArial\fs48\b1\c&HFFFFFF&\3c&H000000&}Welcome to Tokyo Station",
        "Welcome to the lobby",
    ]
    items = [{"index": 1, "text": "Καλώς ήρθατε στον σταθμό του Τόκιο", "src_head": "Welcome to Tokyo"}]
    kept, dropped = filter_by_source_echo(items, src)
    assert dropped == 0
    assert len(kept) == 1


def test_echo_filter_keeps_aligned_html_font_cue():
    # HTML <font> attributes must not crowd visible dialogue out of the 8-token window.
    src = [
        '<font face="Arial" size="24" color="#FFFF00"><i>The train departs now</i></font>',
        "The train arrives later",
    ]
    items = [{"index": 1, "text": "Το τρένο αναχωρεί τώρα", "src_head": "The train departs"}]
    kept, dropped = filter_by_source_echo(items, src)
    assert dropped == 0
    assert len(kept) == 1


def test_echo_filter_drops_shifted_cue_with_shared_ass_prefix():
    # Identical ASS override prefixes must not mask a shift between neighbouring cues.
    prefix = r"{\an8\pos(320,240)\fs28\fnNotoSans\b1\c&HFFFFFF&}"
    src = [
        prefix + "Opening credits begin",
        prefix + "Directed by Akira",
    ]
    items = [
        {"index": 1, "text": "Σκηνοθεσία Ακίρα", "src_head": prefix + "Directed by Akira"},
    ]
    kept, dropped = filter_by_source_echo(items, src)
    assert dropped == 1
    assert kept == []


def test_echo_filter_keeps_tag_only_cue_as_noop():
    # Tag-only cues (no visible tokens after stripping) must remain safe no-ops.
    src = [r"{\an8\pos(320,240)\fs24}", "Hello there friend"]
    items = [
        {"index": 1, "text": "", "src_head": r"{\an8\pos(320,240)}"},
        {"index": 2, "text": "Γεια σου φίλε", "src_head": "Hello there"},
    ]
    kept, dropped = filter_by_source_echo(items, src)
    assert dropped == 0
    assert len(kept) == 2


# --- #4 source-echo guard: request assembly wiring ----------------------------

def _bible():
    return Bible(
        project_name="", target_language="Greek", system_instruction="SYS",
        fingerprint="", glossary={"terms": []}, structured=True,
        model_name="gemini-flash-lite-latest",
    )


def test_episode_request_uses_verified_schema_when_echo_on():
    with patch("services.prompt_assembler.use_source_echo", return_value=True):
        req = assemble_episode_request(_bible(), [{"original": "Hello there friend"}], [0])
    assert req.verify_echo is True
    assert req.response_schema is VerifiedEpisodeTranslationResponse
    assert '"s"' in req.system_instruction   # echo rule appended


def test_episode_request_uses_plain_schema_when_echo_off():
    with patch("services.prompt_assembler.use_source_echo", return_value=False):
        req = assemble_episode_request(_bible(), [{"original": "Hello there friend"}], [0])
    assert req.verify_echo is False
    assert req.response_schema is SceneTranslationResponse
    assert '"s"' not in req.system_instruction


def test_use_source_echo_disabled_when_structured_output_off():
    with patch("utils.storage.load_global_config", return_value={"structured_output_enabled": False}):
        assert use_source_echo("gemini-2.5-flash") is False


def test_use_source_echo_defaults_to_false():
    with patch("utils.storage.load_global_config", return_value={"structured_output_enabled": True}):
        assert use_source_echo("gemini-2.5-flash") is False


def test_episode_request_force_echo_overrides_default():
    with patch("services.prompt_assembler.use_source_echo", return_value=False):
        req = assemble_episode_request(_bible(), [{"original": "Hello there friend"}], [0], force_echo=True)
    assert req.verify_echo is True
    assert req.response_schema is VerifiedEpisodeTranslationResponse
    assert '"s"' in req.system_instruction


def test_cached_translator_singleton_client_per_api_key():
    from services.cached_translator import _get_client, clear_client_cache
    clear_client_cache()
    created = []
    with patch("google.genai.Client", side_effect=lambda **kw: created.append(kw) or object()):
        c1 = _get_client("key-alpha")
        c2 = _get_client("key-alpha")
        c3 = _get_client("key-beta")
    assert c1 is c2
    assert c1 is not c3
    assert len(created) == 2
    clear_client_cache()


def test_compile_bible_propagates_is_japanese_work():
    from services.prompt_assembler import compile_bible

    base_meta = {
        "target_language": "Greek",
        "glossary": {"terms": []},
        "context_guide": "Show guide",
    }
    jp_meta = {**base_meta, "series_type": "anime"}
    western_meta = {**base_meta, "series_type": "standard", "arr_original_language": "English"}

    jp_bible = compile_bible("", jp_meta, "gemini-2.5-flash")
    western_bible = compile_bible("", western_meta, "gemini-2.5-flash")

    assert "JAPANESE NAMES TONOS" in jp_bible.system_instruction
    assert "JAPANESE NAMES TONOS" not in western_bible.system_instruction
    assert jp_bible.fingerprint != western_bible.fingerprint


def test_compute_fingerprint_differs_for_japanese_work():
    from utils.cache_manager import compute_fingerprint

    glossary = {"terms": [{"term": "Hero", "translation": "Ήρωας"}]}
    fp_true = compute_fingerprint(
        glossary,
        "Guide",
        model_name="gemini-2.5-flash",
        target_language="Greek",
        structured=True,
        japanese_work=True,
    )
    fp_false = compute_fingerprint(
        glossary,
        "Guide",
        model_name="gemini-2.5-flash",
        target_language="Greek",
        structured=True,
        japanese_work=False,
    )
    assert fp_true != fp_false


def test_episode_summary_schema_defaults():
    from utils.structured_output import EpisodeTranslationResponse

    ep = EpisodeTranslationResponse(lines=[])
    ver = VerifiedEpisodeTranslationResponse(lines=[])
    assert ep.episode_summary == ""
    assert ver.episode_summary == ""
    assert "episode_summary" not in SceneTranslationResponse.model_fields


def test_parse_episode_summary_extracts_and_handles_edge_cases():
    from utils.structured_output import parse_episode_summary

    assert parse_episode_summary(
        '{"lines":[{"i":1,"t":"Γεια"}],"episode_summary":"  Hero arrives in town.  "}'
    ) == "Hero arrives in town."
    assert parse_episode_summary(
        '<thought>planning</thought>{"lines":[],"episode_summary":"A new rival appears."}'
    ) == "A new rival appears."
    assert parse_episode_summary('{"lines":[{"i":1,"t":"Γεια"}]}') == ""
    assert parse_episode_summary('{"lines":[],"episode_summary":"   "}') == ""
    assert parse_episode_summary('{"lines":[],"episode_summary":null}') == ""
    assert parse_episode_summary('{"lines":[],"episode_summary":123}') == ""
    assert parse_episode_summary("1| Γεια") == ""
    assert parse_episode_summary("") == ""


def test_episode_request_collect_summary_selects_schema_and_rule():
    from utils.structured_output import EpisodeTranslationResponse

    bible = _bible()
    with patch("services.prompt_assembler.use_source_echo", return_value=False):
        req = assemble_episode_request(
            bible,
            [{"original": "Hello there friend"}],
            [0],
            collect_summary=True,
        )
    assert req.verify_echo is False
    assert req.response_schema is EpisodeTranslationResponse
    assert '"episode_summary"' in req.request_rules
    assert '"episode_summary"' in req.system_instruction
    assert '"new_terms"' not in req.request_rules
    assert bible.system_instruction == "SYS"

    with patch("services.prompt_assembler.use_source_echo", return_value=True):
        req_echo = assemble_episode_request(
            bible,
            [{"original": "Hello there friend"}],
            [0],
            collect_summary=True,
        )
    assert req_echo.verify_echo is True
    assert req_echo.response_schema is VerifiedEpisodeTranslationResponse
    assert '"s"' in req_echo.request_rules
    assert '"episode_summary"' in req_echo.request_rules

