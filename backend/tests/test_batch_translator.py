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


def _timed_rows(texts):
    return [
        {
            "start": f"00:00:{i:02d},000",
            "end": f"00:00:{i:02d},500",
            "start_ms": i * 1000,
            "end_ms": i * 1000 + 500,
            "original": text,
            "translated": "",
            "translations": {},
        }
        for i, text in enumerate(texts)
    ]


def _setup_plan_item_mocks(monkeypatch, rows, proj_meta=None):
    from services import batch_translator as bt_mod
    from services.prompt_assembler import Bible

    monkeypatch.setattr(bt_mod.storage, "load_episode", lambda p, e: {"data": rows})
    monkeypatch.setattr(
        bt_mod.storage,
        "load_project_metadata",
        lambda p: proj_meta or {"target_language": "Greek", "glossary": {"terms": []}},
    )
    bible = Bible(
        project_name="ShowA",
        target_language="Greek",
        system_instruction="SYS",
        fingerprint="fp1",
        glossary={"terms": []},
        structured=True,
        model_name="gemini-flash-lite-latest",
    )
    monkeypatch.setattr(bt_mod, "compile_bible", lambda *a, **kw: bible)
    return bible


def test_plan_item_tm_exact_match_prefill_and_index_map(monkeypatch):
    import utils.translation_memory as tm_mod

    rows = _timed_rows([
        "Hello there",
        "Stay back!",
        "   ",
        "{\\k10}Karaoke",
        "We need to move now",
    ])
    rows[0]["character"] = "Alice"
    rows[1]["character"] = "Bob"
    rows[3]["_ass"] = {"translatable": False}
    rows[4]["character"] = "Alice"
    _setup_plan_item_mocks(monkeypatch, rows)

    captured_calls = {}

    class FakeTM:
        def __init__(self, project, lang_code=None):
            captured_calls["init"] = (project, lang_code)

        def get_exact_matches(
            self,
            source_lines,
            threshold=0.95,
            max_words=None,
            require_same_speaker=False,
            speakers=None,
        ):
            captured_calls["exact"] = {
                "source_lines": source_lines,
                "threshold": threshold,
                "max_words": max_words,
                "require_same_speaker": require_same_speaker,
                "speakers": speakers,
            }
            # Match row 0 (normal) and row 3 (ASS passthrough — must NOT be overwritten)
            return {
                0: {"target": "Γεια σου", "is_user_edited": False, "episode": "E01"},
                3: {"target": "SHOULD NOT OVERWRITE", "is_user_edited": True, "episode": "E01"},
            }

        def build_few_shot_block(self, *args, **kwargs):
            return ""

    monkeypatch.setattr(tm_mod, "TranslationMemory", FakeTM)

    bt = BatchTranslator()
    item = {"id": "q1", "project_name": "ShowA", "episode_name": "E02"}
    config = {
        "tm_enabled": True,
        "tm_exact_match_threshold": 0.97,
        "tm_exact_reuse_max_words": 8,
        "tm_exact_reuse_require_same_speaker": True,
    }
    plan, reqs = bt._plan_item(item, config)

    assert captured_calls["init"] == ("ShowA", "el")
    assert captured_calls["exact"]["threshold"] == 0.97
    assert captured_calls["exact"]["max_words"] == 8
    assert captured_calls["exact"]["require_same_speaker"] is True
    assert captured_calls["exact"]["speakers"] == ["Alice", "Bob", "", "", "Alice"]

    # Row 0 pre-filled from TM
    assert plan.rows[0]["translations"]["el"] == "Γεια σου"
    assert plan.rows[0]["translated"] == "Γεια σου"
    assert plan.rows[0]["from_tm"] is True

    # Row 3 ASS passthrough untouched by TM
    assert plan.rows[3]["translated"] == "{\\k10}Karaoke"
    assert plan.rows[3]["translations"]["el"] == "{\\k10}Karaoke"
    assert not plan.rows[3].get("from_tm")

    # Only rows 1 and 4 remain for LLM translation, with exact global indices
    assert plan.n_scenes == 1
    assert len(reqs) == 1
    assert reqs[0].index_map == [1, 4]
    assert reqs[0].expected_count == 2
    assert "Stay back!" in reqs[0].prompt
    assert "We need to move now" in reqs[0].prompt
    assert "Hello there" not in reqs[0].prompt


def test_plan_item_secondary_language_does_not_overwrite_primary_translated(monkeypatch):
    import utils.translation_memory as tm_mod

    rows = _timed_rows(["Hello there", "Another line"])
    rows[0]["translated"] = "Γεια σου"
    rows[0]["translations"] = {"el": "Γεια σου"}
    _setup_plan_item_mocks(monkeypatch, rows)

    class FakeTM:
        def __init__(self, project, lang_code=None):
            self.lang_code = lang_code

        def get_exact_matches(self, source_lines, **kwargs):
            return {0: {"target": "Bonjour", "is_user_edited": False, "episode": "E01"}}

        def build_few_shot_block(self, *args, **kwargs):
            return ""

    monkeypatch.setattr(tm_mod, "TranslationMemory", FakeTM)

    bt = BatchTranslator()
    item = {"id": "q2", "project_name": "ShowA", "episode_name": "E02", "lang": "fr"}
    plan, reqs = bt._plan_item(item, {"tm_enabled": True})

    assert plan.is_primary is False
    assert plan.target_code == "fr"
    assert plan.rows[0]["translations"]["fr"] == "Bonjour"
    assert plan.rows[0]["translated"] == "Γεια σου"  # primary untouched
    assert plan.rows[0]["from_tm"] is True
    assert len(reqs) == 1
    assert reqs[0].index_map == [1]


def test_plan_item_injects_few_shot_block_into_scene_request(monkeypatch):
    import utils.translation_memory as tm_mod
    from services import batch_translator as bt_mod

    rows = _timed_rows(["Let's go home now", "I am ready"])
    _setup_plan_item_mocks(monkeypatch, rows)

    few_shot_calls = []

    class FakeTM:
        def __init__(self, project, lang_code=None):
            pass

        def get_exact_matches(self, source_lines, **kwargs):
            return {}

        def build_few_shot_block(
            self,
            source_lines,
            target_language="Greek",
            max_examples=5,
            similarity_threshold=0.80,
            exact_threshold=0.95,
            reused_indices=None,
        ):
            few_shot_calls.append({
                "source_lines": source_lines,
                "target_language": target_language,
                "similarity_threshold": similarity_threshold,
                "exact_threshold": exact_threshold,
            })
            return "Previous translations for reference:\n  EN: Let's go home\n  GR: Πάμε σπίτι"

    monkeypatch.setattr(tm_mod, "TranslationMemory", FakeTM)

    seen_assemble_kwargs = []
    orig_assemble = bt_mod.assemble_scene_request

    def spy_assemble(*args, **kwargs):
        seen_assemble_kwargs.append(kwargs)
        return orig_assemble(*args, **kwargs)

    monkeypatch.setattr(bt_mod, "assemble_scene_request", spy_assemble)

    bt = BatchTranslator()
    item = {"id": "q3", "project_name": "ShowA", "episode_name": "E02"}
    config = {
        "tm_enabled": True,
        "tm_similarity_threshold": 0.82,
        "tm_exact_match_threshold": 0.96,
    }
    plan, reqs = bt._plan_item(item, config)

    assert len(few_shot_calls) == 1
    assert few_shot_calls[0]["similarity_threshold"] == 0.82
    assert few_shot_calls[0]["exact_threshold"] == 0.96
    assert len(seen_assemble_kwargs) == 1
    assert "Πάμε σπίτι" in seen_assemble_kwargs[0]["few_shot_block"]
    assert "Πάμε σπίτι" in reqs[0].prompt


def test_run_once_completes_100_percent_tm_hit_locally(monkeypatch):
    import asyncio
    import sys
    import types

    class FakeQueue:
        def __init__(self):
            self.repended = []
            self.updated = []

        def claim_backlog_window(self, n):
            return [{"id": "tm-full", "project_name": "ShowA", "episode_name": "E03"}]

        def repend(self, item_id):
            self.repended.append(item_id)

        def update_status(self, item_id, **kwargs):
            self.updated.append((item_id, kwargs))

    bt = BatchTranslator()
    bt.queue = FakeQueue()

    rows = [
        {"original": "Hello", "translated": "Γεια", "translations": {"el": "Γεια"}, "from_tm": True},
        {"original": "Bye", "translated": "Αντίο", "translations": {"el": "Αντίο"}, "from_tm": True},
    ]
    plan = _ItemPlan(
        item={"id": "tm-full", "project_name": "ShowA", "episode_name": "E03"},
        rows=rows,
        target_code="el",
        is_primary=True,
        n_scenes=0,
        model="gemini-flash-lite-latest",
    )

    write_called = []
    monkeypatch.setattr(bt, "_over_budget", lambda cfg: False)
    monkeypatch.setattr(bt, "_plan_item", lambda it, cfg: (plan, []))
    monkeypatch.setattr(bt, "_write_target", lambda p, s: (write_called.append((p, s)), 0)[1])
    monkeypatch.setattr("services.engine_policy.takes_queue", lambda engine, cfg: True)

    batches_create_called = []

    class FakeBatches:
        def create(self, **kwargs):
            batches_create_called.append(kwargs)
            raise AssertionError("client.batches.create must not be called for 100% TM hit")

    class FakeClient:
        def __init__(self):
            self.batches = FakeBatches()

    fake_genai = types.SimpleNamespace(Client=FakeClient)
    fake_google = sys.modules.get("google") or types.ModuleType("google")
    monkeypatch.setattr(fake_google, "genai", fake_genai, raising=False)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)

    applied = asyncio.run(bt.run_once({"batch_api_enabled": True, "queue_worker_paused": False}))

    assert applied == 1
    assert batches_create_called == []
    assert bt.queue.repended == []
    assert len(write_called) == 1
    assert len(bt.queue.updated) == 1
    assert bt.queue.updated[0][0] == "tm-full"
    assert bt.queue.updated[0][1]["status"] == "completed"


def test_write_target_filters_tm_writeback_correctly(monkeypatch):
    from services import batch_translator as bt_mod

    rows = [
        # Short line (<= 3 words) -> INCLUDE
        {"original": "Yes, sir.", "translated": "Μάλιστα, κύριε.", "translations": {"el": "Μάλιστα, κύριε."}},
        # Long recurring line (count >= 2) -> INCLUDE
        {"original": "Previously on our favorite television series", "translated": "Προηγουμένως στη σειρά", "translations": {"el": "Προηγουμένως στη σειρά"}},
        # Long unique line (count == 1, > 3 words) -> SKIP
        {"original": "This is a completely unique long sentence", "translated": "Μοναδική πρόταση", "translations": {"el": "Μοναδική πρόταση"}},
        # Short line flagged needs_review -> SKIP
        {"original": "Stop!", "translated": "Σταμάτα!", "translations": {"el": "Σταμάτα!"}, "needs_review": True},
        # ASS passthrough line -> SKIP
        {"original": "{\\k10}La", "translated": "{\\k10}La", "translations": {"el": "{\\k10}La"}, "_ass": {"translatable": False}},
        # Gap line (empty translation) -> SKIP
        {"original": "Wait", "translated": "", "translations": {}},
    ]

    recorded = []

    class FakeTM:
        def add_translations(self, sources, targets, episode_name):
            recorded.append((sources, targets, episode_name))
            return len(sources)

    monkeypatch.setattr(bt_mod.storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(bt_mod.storage, "save_episode", lambda *a, **kw: None)
    monkeypatch.setattr(
        bt_mod.storage,
        "get_project_line_frequencies",
        lambda p: {
            "previously on our favorite television series": 3,
            "this is a completely unique long sentence": 1,
        },
    )

    plan = _ItemPlan(
        item={"id": "w1", "project_name": "ShowA", "episode_name": "E04"},
        rows=rows,
        target_code="el",
        is_primary=True,
        n_scenes=1,
        tm=FakeTM(),
        tm_enabled=True,
    )
    bt = BatchTranslator()
    review_count = bt._write_target(plan, stats={"ok": True, "review_count": 1, "gap_count": 1})

    assert review_count == 1
    assert len(recorded) == 1
    sources, targets, ep = recorded[0]
    assert ep == "E04"
    assert sources == ["Yes, sir.", "Previously on our favorite television series"]
    assert targets == ["Μάλιστα, κύριε.", "Προηγουμένως στη σειρά"]


def test_tm_disabled_and_exception_fallback(monkeypatch):
    import json
    import utils.translation_memory as tm_mod
    from services import batch_translator as bt_mod

    # 1. tm_enabled=False and options.disable_tm=True must never instantiate TranslationMemory
    tm_init_calls = []

    class FailIfCalledTM:
        def __init__(self, *a, **kw):
            tm_init_calls.append((a, kw))
            raise AssertionError("TranslationMemory should not be instantiated when disabled")

    monkeypatch.setattr(tm_mod, "TranslationMemory", FailIfCalledTM)

    rows = _timed_rows(["Hello", "World"])
    _setup_plan_item_mocks(monkeypatch, rows)
    bt = BatchTranslator()

    plan1, reqs1 = bt._plan_item(
        {"id": "d1", "project_name": "ShowA", "episode_name": "E05"},
        {"tm_enabled": False},
    )
    assert plan1.tm_enabled is False
    assert len(reqs1) == 1
    assert reqs1[0].index_map == [0, 1]

    rows2 = _timed_rows(["Hello", "World"])
    _setup_plan_item_mocks(monkeypatch, rows2)
    plan2, reqs2 = bt._plan_item(
        {
            "id": "d2",
            "project_name": "ShowA",
            "episode_name": "E05",
            "options": json.dumps({"disable_tm": True}),
        },
        {"tm_enabled": True},
    )
    assert plan2.tm_enabled is False
    assert len(reqs2) == 1
    assert tm_init_calls == []

    # _write_target with tm_enabled=False also never calls TM
    monkeypatch.setattr(bt_mod.storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(bt_mod.storage, "save_episode", lambda *a, **kw: None)
    assert bt._write_target(plan1, stats={"ok": True, "review_count": 0, "gap_count": 0}) == 0
    assert tm_init_calls == []

    # 2. TM exceptions during planning and writeback fall back cleanly
    class BrokenTM:
        def __init__(self, project, lang_code=None):
            pass

        def get_exact_matches(self, *a, **kw):
            raise RuntimeError("LanceDB read error")

        def build_few_shot_block(self, *a, **kw):
            raise RuntimeError("ONNX error")

        def add_translations(self, *a, **kw):
            raise RuntimeError("LanceDB write error")

    monkeypatch.setattr(tm_mod, "TranslationMemory", BrokenTM)
    monkeypatch.setattr(bt_mod.storage, "get_project_line_frequencies", lambda p: {})

    rows3 = _timed_rows(["Line one", "Line two"])
    _setup_plan_item_mocks(monkeypatch, rows3)
    plan3, reqs3 = bt._plan_item(
        {"id": "err1", "project_name": "ShowA", "episode_name": "E06"},
        {"tm_enabled": True},
    )
    assert len(reqs3) == 1
    assert reqs3[0].index_map == [0, 1]

    plan3.rows[0]["translations"]["el"] = "Γραμμή ένα"
    plan3.rows[0]["translated"] = "Γραμμή ένα"
    plan3.rows[1]["translations"]["el"] = "Γραμμή δύο"
    plan3.rows[1]["translated"] = "Γραμμή δύο"
    # Must not raise even though BrokenTM.add_translations raises RuntimeError
    rc = bt._write_target(plan3, stats={"ok": True, "review_count": 0, "gap_count": 0})
    assert rc == 0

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

