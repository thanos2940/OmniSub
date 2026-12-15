"""Batch translator v2 (D3 parity rebuild) — network-free behavior tests.

Covers scene-response mapping via the request index_map, gap detection/flagging,
the >20%-missing re-pend gate, and the typed InlinedRequest payload carrying the
system instruction + schema + thinking config.
"""

from services.batch_translator import BatchTranslator, _ItemPlan
from services.prompt_assembler import TranslationRequest


def _rows(n):
    return [{"original": f"line {i}", "translated": "", "translations": {}} for i in range(n)]


def _req(start, count, structured=False):
    return TranslationRequest(
        system_instruction="SYS", prompt="P", response_schema=None,
        expected_count=count, structured=structured,
        index_map=list(range(start, start + count)),
    )


def test_apply_scene_maps_by_index_with_offset():
    rows = _rows(6)
    plan = _ItemPlan(item={"id": "x", "project_name": "TP", "episode_name": "E01"},
                     rows=rows, target_code="el", is_primary=True, n_scenes=2)
    # Scene 2 covers rows 3..5.
    req = _req(start=3, count=3)
    text = "1| alpha\n2| beta\n3| gamma"
    BatchTranslator._apply_scene(plan, req, text)
    assert rows[3]["translated"] == "alpha"
    assert rows[5]["translations"]["el"] == "gamma"
    assert rows[0]["translated"] == ""  # outside the scene, untouched
    assert plan.scenes_applied == 1


def test_finalize_flags_gap_lines():
    rows = _rows(5)
    for i in range(4):  # translate 4/5 -> one gap (20%, still ok)
        rows[i]["translations"] = {"el": f"t{i}"}
        rows[i]["translated"] = f"t{i}"
    plan = _ItemPlan(item={"id": "x"}, rows=rows, target_code="el", is_primary=True, n_scenes=1)
    stats = BatchTranslator._finalize_item(plan)
    assert stats["gap_count"] == 1
    assert stats["review_count"] == 1
    assert stats["ok"] is True
    assert rows[4]["needs_review"] is True
    assert "batch API gap" in rows[4]["review_issues"]


def test_finalize_repends_when_mostly_missing():
    rows = _rows(10)
    rows[0]["translations"] = {"el": "t0"}
    rows[0]["translated"] = "t0"
    plan = _ItemPlan(item={"id": "x"}, rows=rows, target_code="el", is_primary=True, n_scenes=1)
    stats = BatchTranslator._finalize_item(plan)
    assert stats["ok"] is False
    assert stats["gap_count"] == 9


def test_finalize_ignores_blank_source_lines():
    rows = _rows(3)
    rows[1]["original"] = "   "  # blank cue never counts as a gap
    rows[0]["translations"] = {"el": "a"}
    rows[2]["translations"] = {"el": "c"}
    plan = _ItemPlan(item={"id": "x"}, rows=rows, target_code="el", is_primary=True, n_scenes=1)
    stats = BatchTranslator._finalize_item(plan)
    assert stats["gap_count"] == 0
    assert stats["ok"] is True


def test_inline_request_carries_system_instruction_and_thinking():
    from utils.structured_output import SceneTranslationResponse
    req = TranslationRequest(
        system_instruction="SYS RULES", prompt="translate me",
        response_schema=SceneTranslationResponse, expected_count=1,
        structured=True, index_map=[0],
    )
    inline = BatchTranslator._to_inline_request(req, "gemini-3.1-flash-lite")
    assert inline.config.system_instruction == "SYS RULES"
    # The SDK normalizes dict contents into typed Content objects.
    assert inline.contents[0].parts[0].text == "translate me"
    assert inline.config.response_mime_type == "application/json"
    # D2: translation defaults to thinking off on flash models.
    assert inline.config.thinking_config is not None
    assert inline.config.thinking_config.thinking_budget == 0


def test_plan_item_glossary_boundaries_and_150_term_reduction(monkeypatch):
    """BatchTranslator._plan_item caps Bible at SYSTEM_GLOSSARY_LIMIT and sends per-scene terms above 60."""
    from adk_agents.translator_agent import build_translator_instruction
    from utils import storage

    # 4 scenes (10 cues each, separated by >3000ms gaps) so build_scene_ast yields 4 scenes
    scene_templates = [
        ("Name0 meets Name1.", 0),
        ("Name10 enters the hall.", 60),
        ("Name20 speaks to Name21.", 120),
        ("Name59 waits outside.", 180),
    ]
    rows = []
    idx = 1
    for line_text, base_sec in scene_templates:
        for k in range(10):
            sec = base_sec + k * 2
            mm, ss = divmod(sec, 60)
            mm2, ss2 = divmod(sec + 1, 60)
            rows.append({
                "index": idx,
                "original": line_text if k == 0 else f"Filler dialogue line {idx}.",
                "timecode": f"00:{mm:02d}:{ss:02d},000 --> 00:{mm2:02d}:{ss2:02d},000",
            })
            idx += 1

    def _run_plan(n_terms):
        glossary = {
            "terms": [
                {"term": f"Name{i}", "translation": f"Όνομα{i}", "type": "person", "gender": "masculine"}
                for i in range(n_terms)
            ]
        }
        proj_meta = {"show_name": "BigShow", "target_language": "Greek", "glossary": glossary, "context_guide": "Guide"}
        monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": [dict(r) for r in rows]})
        monkeypatch.setattr(storage, "load_project_metadata", lambda p: proj_meta)
        monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda p: proj_meta)
        bt = BatchTranslator()
        item = {"id": "item1", "project_name": "BigShow", "episode_name": "S01E01", "lang": "el"}
        return glossary, bt._plan_item(item, {"max_lines_per_scene": 10})

    # 60 terms: full table embedded in system_instruction, no duplicate priority block
    _, (plan60, reqs60) = _run_plan(60)
    assert plan60.n_scenes == 4 and len(reqs60) == 4
    for req in reqs60:
        assert "Name59|Όνομα59" in req.system_instruction
        assert "Priority glossary for this scene:" not in req.prompt

    # 61, 80, 150 terms: placeholder in system_instruction + per-scene matched terms in prompt
    for n in (61, 80, 150):
        glossary, (plan, reqs) = _run_plan(n)
        assert plan.n_scenes == 4 and len(reqs) == 4
        for req in reqs:
            assert "Name0|" not in req.system_instruction
            assert "Priority glossary for this scene" in req.system_instruction
            assert "Priority glossary for this scene:" in req.prompt
        assert "Name0 -> Όνομα0" in reqs[0].prompt and "Name59 -> Όνομα59" not in reqs[0].prompt
        assert "Name59 -> Όνομα59" in reqs[3].prompt and "Name0 -> Όνομα0" not in reqs[3].prompt

        if n == 150:
            uncapped_sys = build_translator_instruction("Greek", glossary, "Guide", structured=reqs[0].structured)
            # Measure glossary overhead across 4 scenes: uncapped repeats full table 4x + priority blocks
            base_sys_len = len(build_translator_instruction("Greek", {"terms": []}, "Guide", structured=reqs[0].structured))
            uncapped_glossary_chars = 4 * (len(uncapped_sys) - base_sys_len) + sum(
                len(r.prompt.split("1|")[0]) for r in reqs
            )
            capped_glossary_chars = sum(
                (len(r.system_instruction) - base_sys_len) + len(r.prompt.split("1|")[0]) for r in reqs
            )
            reduction = 1.0 - (capped_glossary_chars / uncapped_glossary_chars)
            assert reduction > 0.85

