"""Batch translator v2 (D3 parity rebuild) — network-free behavior tests.

Covers scene-response mapping via the request index_map, gap detection/flagging,
the >20%-missing re-pend gate, and the typed InlinedRequest payload carrying the
system instruction + schema + thinking config.
"""

import pytest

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
        "episode_request_mode": "scenes",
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
        return glossary, bt._plan_item(item, {"max_lines_per_scene": 10, "episode_request_mode": "scenes"})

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


def _episode_rows_with_pauses(n_cues: int = 500, pause_every: int = 22, pause_ms: int = 4000):
    """Build n_cues SRT rows with a 4-second pause every pause_every lines."""
    rows = []
    t_ms = 0
    for i in range(n_cues):
        if i > 0 and i % pause_every == 0:
            t_ms += pause_ms
        start_ms = t_ms
        end_ms = t_ms + 1500
        t_ms = end_ms + 200
        sh, rem = divmod(start_ms // 1000, 3600)
        sm, ss = divmod(rem, 60)
        eh, erem = divmod(end_ms // 1000, 3600)
        em, es = divmod(erem, 60)
        rows.append({
            "index": i + 1,
            "timecode": f"{sh:02d}:{sm:02d}:{ss:02d},{start_ms % 1000:03d} --> {eh:02d}:{em:02d}:{es:02d},{end_ms % 1000:03d}",
            "original": f"Dialogue line {i + 1}.",
            "translated": "",
            "translations": {},
        })
    return rows


def test_plan_item_500_cues_whole_episode_and_macro_chunks(monkeypatch):
    """500-cue episode with 4s pauses every 22 lines yields 1 req in auto mode and <=2 in scenes+macro mode."""
    rows_auto = _episode_rows_with_pauses(500, pause_every=22, pause_ms=4000)
    _setup_plan_item_mocks(monkeypatch, rows_auto)
    bt = BatchTranslator()
    item = {"id": "ep500", "project_name": "ShowA", "episode_name": "S01E01"}

    # Default auto mode: 500 <= 1200 -> 1 whole-episode request
    plan_auto, reqs_auto = bt._plan_item(item, {"tm_enabled": False})
    assert len(reqs_auto) == 1
    assert plan_auto.n_scenes == 1
    assert len(reqs_auto[0].index_map) == 500
    assert reqs_auto[0].expected_count == 500

    # Scenes mode with macro_chunking enabled: <= 2 macro-chunk requests
    rows_macro = _episode_rows_with_pauses(500, pause_every=22, pause_ms=4000)
    _setup_plan_item_mocks(monkeypatch, rows_macro)
    plan_macro, reqs_macro = bt._plan_item(
        item,
        {"tm_enabled": False, "episode_request_mode": "scenes", "macro_chunking": True},
    )
    assert 1 <= len(reqs_macro) <= 2
    assert plan_macro.n_scenes == len(reqs_macro)
    covered = [idx for req in reqs_macro for idx in req.index_map]
    assert covered == list(range(500))


def test_plan_item_calls_tm_search_once_across_multi_chunk_episode(monkeypatch):
    """BatchTranslator._plan_item calls tm.search once per episode and injects formatted few-shot examples per chunk."""
    import utils.translation_memory as tm_mod

    rows = _episode_rows_with_pauses(500, pause_every=22, pause_ms=4000)
    _setup_plan_item_mocks(monkeypatch, rows)

    search_calls = []

    class FakeSearchTM:
        def __init__(self, project, lang_code=None):
            pass

        def get_exact_matches(self, source_lines, **kwargs):
            return {}

        def search(self, source_lines, top_k=2, similarity_threshold=0.80):
            search_calls.append((len(source_lines), top_k, similarity_threshold))
            # Provide matches for lines in both halves of the 500-cue episode
            return {
                5: [{
                    "source": "Early cue match",
                    "target": "Πρώιμη αντιστοιχία",
                    "score": 0.88,
                    "episode": "E00",
                    "is_user_edited": True,
                }],
                450: [{
                    "source": "Late cue match",
                    "target": "Όψιμη αντιστοιχία",
                    "score": 0.87,
                    "episode": "E00",
                    "is_user_edited": False,
                }],
            }

        def build_few_shot_block(self, *a, **kw):
            raise AssertionError("build_few_shot_block must not be called when search is available")

    monkeypatch.setattr(tm_mod, "TranslationMemory", FakeSearchTM)

    bt = BatchTranslator()
    item = {"id": "tm-ep", "project_name": "ShowA", "episode_name": "S01E02"}
    plan, reqs = bt._plan_item(
        item,
        {
            "tm_enabled": True,
            "episode_request_mode": "scenes",
            "macro_chunking": True,
            "tm_similarity_threshold": 0.81,
        },
    )

    assert len(reqs) == 2
    assert len(search_calls) == 1
    assert search_calls[0] == (500, 2, 0.81)
    assert "Πρώιμη αντιστοιχία" in reqs[0].prompt
    assert "Όψιμη αντιστοιχία" not in reqs[0].prompt
    assert "Όψιμη αντιστοιχία" in reqs[1].prompt
    assert "Πρώιμη αντιστοιχία" not in reqs[1].prompt


def test_apply_scene_verify_echo_filters_shifted_lines_and_respects_is_primary():
    """_apply_scene filters shifted lines when req.verify_echo=True and isolates secondary language."""
    rows = [
        {"original": "Good morning everyone here", "translated": "Existing EL 1", "translations": {"el": "Existing EL 1"}},
        {"original": "Please open the red door", "translated": "Existing EL 2", "translations": {"el": "Existing EL 2"}},
    ]
    plan = _ItemPlan(
        item={"id": "sec", "project_name": "TP", "episode_name": "E01"},
        rows=rows,
        target_code="fr",
        is_primary=False,
        n_scenes=1,
    )
    req = TranslationRequest(
        system_instruction="SYS",
        prompt="P",
        response_schema=None,
        expected_count=2,
        structured=True,
        index_map=[0, 1],
        verify_echo=True,
    )
    # Line 1 matches its own source echo; line 2 echoes line 1 (shifted!) -> must be dropped
    payload = (
        '{"lines": ['
        '{"i": 1, "s": "Good morning everyone", "t": "Bonjour tout le monde"},'
        '{"i": 2, "s": "Good morning everyone", "t": "Shifted wrong text"}'
        ']}'
    )
    BatchTranslator._apply_scene(plan, req, payload)
    assert rows[0]["translations"]["fr"] == "Bonjour tout le monde"
    assert rows[0]["translated"] == "Existing EL 1"  # primary untouched
    assert "fr" not in rows[1]["translations"]  # dropped by source-echo check
    assert rows[1]["translated"] == "Existing EL 2"  # primary untouched


def test_run_once_saves_partial_translations_before_repend_when_gaps_exceed_20_pct(monkeypatch):
    """When gaps exceed 20%, run_once persists partial translations without setting meta['translated']=True before repend."""
    import asyncio
    import sys
    import types
    from services import batch_translator as bt_mod

    call_order = []

    class FakeQueue:
        def __init__(self):
            self.repended = []
            self.updated = []

        def claim_backlog_window(self, n):
            return [{"id": "partial-1", "project_name": "ShowA", "episode_name": "S01E05"}]

        def repend(self, item_id):
            call_order.append(("repend", item_id))
            self.repended.append(item_id)

        def update_status(self, item_id, **kwargs):
            self.updated.append((item_id, kwargs))

    bt = BatchTranslator()
    bt.queue = FakeQueue()

    rows = _rows(10)
    plan = _ItemPlan(
        item={"id": "partial-1", "project_name": "ShowA", "episode_name": "S01E05"},
        rows=rows,
        target_code="el",
        is_primary=True,
        n_scenes=1,
        model="gemini-flash-lite-latest",
    )
    req = _req(start=0, count=10, structured=False)

    saved_calls = []

    def fake_load_meta(project, episode):
        return {"line_count": 10}

    def fake_save_episode(project, episode, saved_rows, meta, **kw):
        call_order.append(("save_episode", project, episode))
        saved_calls.append((project, episode, [dict(r) for r in saved_rows], dict(meta)))

    monkeypatch.setattr(bt_mod.storage, "load_episode_metadata", fake_load_meta)
    monkeypatch.setattr(bt_mod.storage, "save_episode", fake_save_episode)
    monkeypatch.setattr(bt, "_over_budget", lambda cfg: False)
    monkeypatch.setattr(bt, "_plan_item", lambda it, cfg: (plan, [req]))
    monkeypatch.setattr("services.engine_policy.takes_queue", lambda engine, cfg: True)

    async def fast_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    # Return only 5/10 lines (50% gap > 20%)
    partial_resp_text = "\n".join(f"{i}| Μετάφραση {i}" for i in range(1, 6))
    fake_job = types.SimpleNamespace(
        name="batches/job1",
        state="JOB_STATE_SUCCEEDED",
        dest=types.SimpleNamespace(
            inlined_responses=[
                types.SimpleNamespace(response=types.SimpleNamespace(text=partial_resp_text))
            ]
        ),
    )

    class FakeBatches:
        def create(self, **kwargs):
            return types.SimpleNamespace(name="batches/job1")

        def get(self, name):
            return fake_job

    class FakeClient:
        def __init__(self):
            self.batches = FakeBatches()

    from google.genai import types as real_genai_types
    fake_genai = types.SimpleNamespace(Client=FakeClient, types=real_genai_types)
    fake_google = sys.modules.get("google") or types.ModuleType("google")
    monkeypatch.setattr(fake_google, "genai", fake_genai, raising=False)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)

    applied = asyncio.run(bt.run_once({"batch_api_enabled": True, "queue_worker_paused": False}))

    assert applied == 0
    assert bt.queue.repended == ["partial-1"]
    assert bt.queue.updated == []
    assert len(saved_calls) == 1
    assert call_order == [
        ("save_episode", "ShowA", "S01E05"),
        ("repend", "partial-1"),
    ]
    _, _, saved_rows, saved_meta = saved_calls[0]
    assert saved_meta.get("translated") is not True
    assert saved_rows[0]["translated"] == "Μετάφραση 1"
    assert saved_rows[4]["translated"] == "Μετάφραση 5"
    assert saved_rows[5]["translated"] == ""


def test_plan_item_whole_episode_caps_tm_search_deterministically(monkeypatch):
    """BatchTranslator._plan_item caps tm.search in whole-episode mode and still injects 5 few-shot examples."""
    import utils.translation_memory as tm_mod
    from utils.translation_memory import WHOLE_EPISODE_TM_SEARCH_CAP, sample_lines_for_few_shot

    rows = _episode_rows_with_pauses(500, pause_every=22, pause_ms=4000)
    _setup_plan_item_mocks(monkeypatch, rows)

    search_calls = []

    class FakeWholeSearchTM:
        def __init__(self, project, lang_code=None):
            pass

        def get_exact_matches(self, source_lines, **kwargs):
            return {}

        def search(self, source_lines, top_k=2, similarity_threshold=0.80):
            search_calls.append(list(source_lines))
            return {
                k: [{
                    "source": f"Matched source {k}",
                    "target": f"Αντιστοιχία {k}",
                    "score": 0.88,
                    "episode": "E00",
                    "is_user_edited": False,
                }]
                for k in range(min(7, len(source_lines)))
            }

    monkeypatch.setattr(tm_mod, "TranslationMemory", FakeWholeSearchTM)

    bt = BatchTranslator()
    item = {"id": "tm-whole", "project_name": "ShowA", "episode_name": "S01E02"}
    cfg = {"tm_enabled": True, "episode_request_mode": "auto"}

    plan1, reqs1 = bt._plan_item(item, cfg)
    _setup_plan_item_mocks(monkeypatch, _episode_rows_with_pauses(500, pause_every=22, pause_ms=4000))
    plan2, reqs2 = bt._plan_item(item, cfg)

    assert len(reqs1) == 1 and len(reqs2) == 1
    assert len(search_calls) == 2
    assert len(search_calls[0]) == WHOLE_EPISODE_TM_SEARCH_CAP
    assert search_calls[0] == search_calls[1]
    expected_indices = sample_lines_for_few_shot(list(range(500)))
    assert search_calls[0] == [f"Dialogue line {i + 1}." for i in expected_indices]
    assert reqs1[0].prompt.count("Αντιστοιχία ") == 5


def test_plan_item_applies_song_lyrics_memory_when_enabled(monkeypatch):
    """_plan_item prefills lyric cues from song_lyrics_memory before computing untranslated_indices."""
    rows = _timed_rows([
        "Fly high into the sky",
        "Wait for me!",
        "Never give up the dream",
    ])
    rows[0]["_ass"] = {"kind": "lyrics", "style": "OP_Romaji", "translatable": True}
    rows[2]["_ass"] = {"reason": "lyrics", "style": "ED", "translatable": True}

    proj_meta = {
        "target_language": "Greek",
        "glossary": {"terms": []},
        "song_lyrics_memory": {
            "Fly high into the sky": "Πέτα ψηλά στον ουρανό",
        },
    }
    _setup_plan_item_mocks(monkeypatch, rows, proj_meta=proj_meta)

    bt = BatchTranslator()
    item = {"id": "lyr1", "project_name": "ShowA", "episode_name": "E01"}
    plan, reqs = bt._plan_item(item, {"tm_enabled": False})

    # Row 0 was prefilled from song_lyrics_memory and excluded from LLM request.
    assert plan.rows[0]["translated"] == "Πέτα ψηλά στον ουρανό"
    assert plan.rows[0]["translations"]["el"] == "Πέτα ψηλά στον ουρανό"
    assert plan.rows[0]["from_lyrics_memory"] is True
    assert len(reqs) == 1
    assert reqs[0].index_map == [1, 2]
    assert "Fly high into the sky" not in reqs[0].prompt
    assert "Wait for me!" in reqs[0].prompt
    assert "Never give up the dream" in reqs[0].prompt

    # When translate_lyrics is disabled in project settings, lyrics memory is skipped,
    # the lyric cue passes through with authored text, and is excluded from LLM dispatch.
    rows_disabled = _timed_rows(["Fly high into the sky", "Wait for me!"])
    rows_disabled[0]["_ass"] = {"kind": "lyrics", "style": "OP_Romaji", "translatable": True}
    proj_meta_disabled = {
        "target_language": "Greek",
        "glossary": {"terms": []},
        "settings": {"translate_lyrics": False},
        "song_lyrics_memory": {"Fly high into the sky": "Πέτα ψηλά στον ουρανό"},
    }
    _setup_plan_item_mocks(monkeypatch, rows_disabled, proj_meta=proj_meta_disabled)
    plan_off, reqs_off = bt._plan_item(item, {"tm_enabled": False})
    assert plan_off.rows[0]["translated"] == "Fly high into the sky"
    assert plan_off.rows[0]["translations"]["el"] == "Fly high into the sky"
    assert not plan_off.rows[0].get("from_lyrics_memory")
    assert reqs_off[0].index_map == [1]
    assert "Fly high into the sky" not in reqs_off[0].prompt


def test_run_once_shares_window_context_batches_writeback_and_records_lyrics(monkeypatch):
    """run_once shares project_meta/bible/TM/vocab per key, batches TM + lyrics writeback once per group, and discards cache on return."""
    import asyncio
    import sys
    import types
    import utils.translation_memory as tm_mod
    import utils.glossary_judgment as gj_mod
    from services import batch_translator as bt_mod
    from services.prompt_assembler import Bible

    episodes_data = {
        ("ShowA", "E01"): _timed_rows(["Fly high", "Yes, sir.", "Unique sentence in ep one only"]),
        ("ShowA", "E02"): _timed_rows(["Fly high", "No way!", "Unique sentence in ep two only"]),
        ("ShowA", "E03"): _timed_rows(["Fly high", "Hold on", "Unique sentence in ep three only"]),
        ("ShowB", "E01"): _timed_rows(["Run fast", "Goodbye"]),
    }
    # Mark row 0 of ShowA episodes as lyrics so record_song_lyrics_memory captures them
    for ep in ("E01", "E02", "E03"):
        episodes_data[("ShowA", ep)][0]["_ass"] = {"kind": "lyrics", "style": "OP", "translatable": True}

    project_metas = {
        "ShowA": {
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
            "song_lyrics_memory": {"Existing lyric": "Υπάρχων στίχος"},
        },
        "ShowB": {
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Villain", "translation": "Κακός"}]},
        },
    }

    counts = {
        "load_project_metadata": [],
        "save_project_metadata": [],
        "compile_bible": [],
        "tm_init": [],
        "project_vocabulary": [],
        "matcher_init": 0,
        "save_episode": [],
        "get_project_line_frequencies": [],
        "tm_add_translations": [],
    }
    call_order = []

    monkeypatch.setattr(
        bt_mod.storage,
        "load_episode",
        lambda p, e: {"data": [dict(r, translations=dict(r["translations"])) for r in episodes_data[(p, e)]]},
    )
    monkeypatch.setattr(bt_mod.storage, "load_episode_metadata", lambda p, e: {})

    def fake_load_proj_meta(project):
        counts["load_project_metadata"].append(project)
        meta = project_metas[project]
        return {
            **meta,
            "song_lyrics_memory": dict(meta.get("song_lyrics_memory") or {}),
        }

    def fake_save_proj_meta(project, meta):
        counts["save_project_metadata"].append((project, dict(meta.get("song_lyrics_memory") or {})))
        project_metas[project] = meta

    def fake_save_episode(project, episode, rows, meta, **kw):
        counts["save_episode"].append((project, episode))
        call_order.append(("save_episode", project, episode))

    def fake_get_freqs(project):
        counts["get_project_line_frequencies"].append(project)
        call_order.append(("get_freqs", project))
        return {}

    monkeypatch.setattr(bt_mod.storage, "load_project_metadata", fake_load_proj_meta)
    monkeypatch.setattr(bt_mod.storage, "save_project_metadata", fake_save_proj_meta)
    monkeypatch.setattr(bt_mod.storage, "save_episode", fake_save_episode)
    monkeypatch.setattr(bt_mod.storage, "get_project_line_frequencies", fake_get_freqs)

    def fake_compile_bible(project, proj_meta, model, target_language=None, explicit_cache=False):
        counts["compile_bible"].append((project, target_language, model))
        return Bible(
            project_name=project,
            target_language=target_language or "Greek",
            system_instruction="SYS",
            fingerprint=f"fp-{project}-{target_language}",
            glossary=proj_meta.get("glossary", {"terms": []}),
            structured=False,
            model_name=model,
            glossary_in_system=False,
        )

    monkeypatch.setattr(bt_mod, "compile_bible", fake_compile_bible)

    def fake_project_vocab(project):
        counts["project_vocabulary"].append(project)
        return {"hero", "villain"}

    monkeypatch.setattr(gj_mod, "project_vocabulary", fake_project_vocab)

    orig_matcher_init = gj_mod.Matcher.__init__

    def spy_matcher_init(self, *args, **kwargs):
        counts["matcher_init"] += 1
        return orig_matcher_init(self, *args, **kwargs)

    monkeypatch.setattr(gj_mod.Matcher, "__init__", spy_matcher_init)

    class SpyTM:
        def __init__(self, project, lang_code=None):
            self.project = project
            self.lang_code = lang_code
            counts["tm_init"].append((project, lang_code))

        def get_exact_matches(self, source_lines, **kwargs):
            return {}

        def build_few_shot_block(self, *a, **kw):
            return ""

        def add_translations(self, sources, targets, episode_name, characters=None):
            counts["tm_add_translations"].append((self.project, self.lang_code, list(sources), list(targets), episode_name))
            call_order.append(("tm_add", self.project, self.lang_code))
            return len(sources)

    monkeypatch.setattr(tm_mod, "TranslationMemory", SpyTM)

    window_items = [
        {"id": "a1", "project_name": "ShowA", "episode_name": "E01"},
        {"id": "a2", "project_name": "ShowA", "episode_name": "E02"},
        {"id": "a3", "project_name": "ShowA", "episode_name": "E03", "lang": "fr", "options": '{"target_language_name": "French"}'},
        {"id": "b1", "project_name": "ShowB", "episode_name": "E01"},
    ]

    class FakeQueue:
        def __init__(self):
            self.batches = [list(window_items), [{"id": "b2", "project_name": "ShowB", "episode_name": "E01"}]]
            self.updated = []
            self.repended = []

        def claim_backlog_window(self, n):
            return self.batches.pop(0) if self.batches else []

        def repend(self, item_id):
            self.repended.append(item_id)

        def update_status(self, item_id, **kwargs):
            self.updated.append((item_id, kwargs))

    bt = BatchTranslator()
    bt.queue = FakeQueue()
    monkeypatch.setattr(bt, "_over_budget", lambda cfg: False)
    monkeypatch.setattr("services.engine_policy.takes_queue", lambda engine, cfg: True)

    async def fast_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    # Responses align 1-to-1 with the 4 submitted whole-episode requests in window 1,
    # and 1 request in window 2.
    response_sets = [
        [
            "1| Πέτα ψηλά\n2| Μάλιστα, κύριε.\n3| Μοναδική πρόταση ένα",
            "1| Πέτα ψηλά\n2| Αποκλείεται!\n3| Μοναδική πρόταση δύο",
            "1| Vole haut\n2| Attends\n3| Phrase unique trois",
            "1| Τρέξε γρήγορα\n2| Αντίο",
        ],
        [
            "1| Τρέξε γρήγορα\n2| Αντίο",
        ],
    ]

    class FakeBatches:
        def __init__(self):
            self.current = []

        def create(self, **kwargs):
            self.current = response_sets.pop(0)
            return types.SimpleNamespace(name="batches/window")

        def get(self, name):
            return types.SimpleNamespace(
                name=name,
                state="JOB_STATE_SUCCEEDED",
                dest=types.SimpleNamespace(
                    inlined_responses=[
                        types.SimpleNamespace(response=types.SimpleNamespace(text=txt))
                        for txt in self.current
                    ]
                ),
            )

    class FakeClient:
        def __init__(self):
            self.batches = FakeBatches()

    from google.genai import types as real_genai_types
    fake_genai = types.SimpleNamespace(Client=FakeClient, types=real_genai_types)
    fake_google = sys.modules.get("google") or types.ModuleType("google")
    monkeypatch.setattr(fake_google, "genai", fake_genai, raising=False)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)

    cfg = {
        "batch_api_enabled": True,
        "queue_worker_paused": False,
        "tm_enabled": True,
        "default_translation_model": "gemini-flash-lite-latest",
    }

    applied1 = asyncio.run(bt.run_once(cfg))
    assert applied1 == 4
    assert bt.queue.repended == []
    assert bt._window_ctx is None

    # Shared window context loaded once per key across the 4 items:
    # - compile_bible: (ShowA, Greek, model), (ShowA, French, model), (ShowB, Greek, model) -> 3 (not 4)
    assert len(counts["compile_bible"]) == 3
    # - TranslationMemory init: (ShowA, el), (ShowA, fr), (ShowB, el) -> 3 (not 4)
    assert len(counts["tm_init"]) == 3
    assert set(counts["tm_init"]) == {("ShowA", "el"), ("ShowA", "fr"), ("ShowB", "el")}
    # - project_vocabulary & Matcher: once per project (ShowA, ShowB) -> 2 (not 4)
    assert len(counts["project_vocabulary"]) == 2
    assert set(counts["project_vocabulary"]) == {"ShowA", "ShowB"}
    assert counts["matcher_init"] == 2
    # - load_project_metadata during planning: ShowA once, ShowB once (+1 reload for ShowA lyrics save)
    assert counts["load_project_metadata"].count("ShowB") == 1
    assert counts["load_project_metadata"].count("ShowA") == 2  # 1 plan + 1 save merge

    # All 4 episodes saved before any get_project_line_frequencies or tm.add_translations
    assert len(counts["save_episode"]) == 4
    first_flush_idx = next(i for i, ev in enumerate(call_order) if ev[0] in ("get_freqs", "tm_add"))
    last_save_idx = max(i for i, ev in enumerate(call_order) if ev[0] == "save_episode")
    assert last_save_idx < first_flush_idx

    # get_project_line_frequencies called ONCE per project (ShowA once even with el+fr, ShowB once)
    assert counts["get_project_line_frequencies"] == ["ShowA", "ShowB"]

    # tm.add_translations called ONCE per (project, target_code) group (3 calls, not 4)
    assert len(counts["tm_add_translations"]) == 3
    show_a_el_call = next(c for c in counts["tm_add_translations"] if c[0] == "ShowA" and c[1] == "el")
    # Combined short lines from BOTH ShowA/E01 and ShowA/E02 in a single add_translations call
    assert "Yes, sir." in show_a_el_call[2]
    assert "No way!" in show_a_el_call[2]
    assert "Unique sentence in ep one only" not in show_a_el_call[2]

    # song_lyrics_memory saved ONCE for ShowA (combining existing + new lyrics), 0 times for ShowB
    assert len(counts["save_project_metadata"]) == 1
    saved_proj, saved_lyrics = counts["save_project_metadata"][0]
    assert saved_proj == "ShowA"
    assert "Existing lyric" not in saved_lyrics
    assert saved_lyrics["el"]["existing lyric"] == "Υπάρχων στίχος"
    assert "fly high" in saved_lyrics["el"]
    assert "fly high" in saved_lyrics["fr"]

    # Window cache must be discarded after run_once returns: a second run_once reloads ShowB fresh.
    applied2 = asyncio.run(bt.run_once(cfg))
    assert applied2 == 1
    assert counts["compile_bible"].count(("ShowB", "Greek", "gemini-flash-lite-latest")) == 2
    assert counts["tm_init"].count(("ShowB", "el")) == 2
    assert counts["project_vocabulary"].count("ShowB") == 2
    assert counts["matcher_init"] == 3


def test_run_once_flushes_lyrics_memory_after_local_100_percent_tm_completion(monkeypatch):
    """When all episodes complete locally (100% TM/lyrics hit), run_once still flushes deferred lyrics/TM writebacks."""
    import asyncio
    import sys
    import types
    import utils.translation_memory as tm_mod
    from services import batch_translator as bt_mod

    rows = _timed_rows(["Sing along", "Hello"])
    rows[0]["_ass"] = {"kind": "lyrics", "style": "OP", "translatable": True}
    # Pre-translated lyric cue + TM-matched dialogue -> 0 LLM requests needed
    rows[0]["translated"] = "Τραγούδα μαζί"
    rows[0]["translations"] = {"el": "Τραγούδα μαζί"}
    _setup_plan_item_mocks(monkeypatch, rows, proj_meta={"target_language": "Greek", "glossary": {"terms": []}})

    saved_proj_meta = []
    monkeypatch.setattr(bt_mod.storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(bt_mod.storage, "save_episode", lambda *a, **kw: None)
    monkeypatch.setattr(bt_mod.storage, "get_project_line_frequencies", lambda p: {})
    monkeypatch.setattr(bt_mod.storage, "save_project_metadata", lambda p, m: saved_proj_meta.append((p, m)))

    tm_adds = []

    class LocalTM:
        def __init__(self, project, lang_code=None):
            pass

        def get_exact_matches(self, source_lines, **kwargs):
            return {1: {"target": "Γεια", "is_user_edited": False, "episode": "E00"}}

        def add_translations(self, sources, targets, episode_name, characters=None):
            tm_adds.append((sources, targets, episode_name))
            return len(sources)

    monkeypatch.setattr(tm_mod, "TranslationMemory", LocalTM)

    class FakeQueue:
        def __init__(self):
            self.updated = []
            self.repended = []

        def claim_backlog_window(self, n):
            return [{"id": "loc1", "project_name": "ShowA", "episode_name": "E01"}]

        def repend(self, item_id):
            self.repended.append(item_id)

        def update_status(self, item_id, **kwargs):
            self.updated.append((item_id, kwargs))

    bt = BatchTranslator()
    bt.queue = FakeQueue()
    monkeypatch.setattr(bt, "_over_budget", lambda cfg: False)
    monkeypatch.setattr("services.engine_policy.takes_queue", lambda engine, cfg: True)

    class FakeClient:
        def __init__(self):
            self.batches = types.SimpleNamespace(create=lambda **kw: (_ for _ in ()).throw(AssertionError("no batch")))

    fake_genai = types.SimpleNamespace(Client=FakeClient)
    fake_google = sys.modules.get("google") or types.ModuleType("google")
    monkeypatch.setattr(fake_google, "genai", fake_genai, raising=False)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)

    applied = asyncio.run(bt.run_once({"batch_api_enabled": True, "queue_worker_paused": False, "tm_enabled": True}))
    assert applied == 1
    assert bt.queue.repended == []
    assert len(bt.queue.updated) == 1 and bt.queue.updated[0][1]["status"] == "completed"
    # Deferred flush ran even though no Gemini batch job was submitted
    assert len(saved_proj_meta) == 1
    assert saved_proj_meta[0][1]["song_lyrics_memory"]["el"]["sing along"] == "Τραγούδα μαζί"
    assert len(tm_adds) == 1
    assert tm_adds[0][0] == ["Sing along"]  # row 1 was from_tm so excluded


def test_run_once_keeps_episodes_saved_and_completed_when_deferred_writeback_raises(monkeypatch):
    """Exceptions during trailing batched TM writeback or lyrics save must not lose saved episodes or fail completed queue items."""
    import asyncio
    import sys
    import types
    import utils.translation_memory as tm_mod
    from services import batch_translator as bt_mod

    episodes = {
        "E01": _timed_rows(["Yes!", "Wait"]),
        "E02": _timed_rows(["No!", "Stop"]),
    }
    episodes["E01"][0]["_ass"] = {"kind": "lyrics", "style": "OP", "translatable": True}

    monkeypatch.setattr(
        bt_mod.storage,
        "load_episode",
        lambda p, e: {"data": [dict(r, translations=dict(r["translations"])) for r in episodes[e]]},
    )
    monkeypatch.setattr(
        bt_mod.storage,
        "load_project_metadata",
        lambda p: {"target_language": "Greek", "glossary": {"terms": []}},
    )
    monkeypatch.setattr(bt_mod.storage, "load_episode_metadata", lambda p, e: {})

    saved_episodes = []
    monkeypatch.setattr(
        bt_mod.storage,
        "save_episode",
        lambda p, e, rows, meta, **kw: saved_episodes.append((p, e, dict(meta))),
    )
    monkeypatch.setattr(bt_mod.storage, "get_project_line_frequencies", lambda p: {})
    monkeypatch.setattr(
        bt_mod.storage,
        "save_project_metadata",
        lambda p, m: (_ for _ in ()).throw(RuntimeError("Disk full during lyrics save")),
    )

    from services.prompt_assembler import Bible
    monkeypatch.setattr(
        bt_mod,
        "compile_bible",
        lambda project, proj_meta, model, target_language=None, explicit_cache=False: Bible(
            project_name=project,
            target_language=target_language or "Greek",
            system_instruction="SYS",
            fingerprint="fp1",
            glossary={"terms": []},
            structured=False,
            model_name=model,
        ),
    )

    class FailingWritebackTM:
        def __init__(self, project, lang_code=None):
            pass

        def get_exact_matches(self, source_lines, **kwargs):
            return {}

        def build_few_shot_block(self, *a, **kw):
            return ""

        def add_translations(self, *a, **kw):
            raise RuntimeError("LanceDB commit failed")

    monkeypatch.setattr(tm_mod, "TranslationMemory", FailingWritebackTM)

    class FakeQueue:
        def __init__(self):
            self.updated = []
            self.repended = []

        def claim_backlog_window(self, n):
            return [
                {"id": "e1", "project_name": "ShowA", "episode_name": "E01"},
                {"id": "e2", "project_name": "ShowA", "episode_name": "E02"},
            ]

        def repend(self, item_id):
            self.repended.append(item_id)

        def update_status(self, item_id, **kwargs):
            self.updated.append((item_id, kwargs))

    bt = BatchTranslator()
    bt.queue = FakeQueue()
    monkeypatch.setattr(bt, "_over_budget", lambda cfg: False)
    monkeypatch.setattr("services.engine_policy.takes_queue", lambda engine, cfg: True)

    async def fast_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    fake_job = types.SimpleNamespace(
        name="batches/failwb",
        state="JOB_STATE_SUCCEEDED",
        dest=types.SimpleNamespace(
            inlined_responses=[
                types.SimpleNamespace(response=types.SimpleNamespace(text="1| Ναι!\n2| Περίμενε")),
                types.SimpleNamespace(response=types.SimpleNamespace(text="1| Όχι!\n2| Σταμάτα")),
            ]
        ),
    )

    class FakeBatches:
        def create(self, **kwargs):
            return types.SimpleNamespace(name="batches/failwb")

        def get(self, name):
            return fake_job

    class FakeClient:
        def __init__(self):
            self.batches = FakeBatches()

    from google.genai import types as real_genai_types
    fake_genai = types.SimpleNamespace(Client=FakeClient, types=real_genai_types)
    fake_google = sys.modules.get("google") or types.ModuleType("google")
    monkeypatch.setattr(fake_google, "genai", fake_genai, raising=False)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)

    applied = asyncio.run(bt.run_once({"batch_api_enabled": True, "queue_worker_paused": False, "tm_enabled": True}))

    assert applied == 2
    assert bt.queue.repended == []
    assert bt._window_ctx is None
    assert len(saved_episodes) == 2
    for _, _, meta in saved_episodes:
        assert meta["translated"] is True
        assert meta["translation_status"] == "completed"
    assert [item_id for item_id, _ in bt.queue.updated] == ["e1", "e2"]
    assert all(kwargs["status"] == "completed" for _, kwargs in bt.queue.updated)


def test_plan_item_stores_target_name_on_item_plan(monkeypatch):
    """_plan_item resolves and stores target_name on _ItemPlan for primary and secondary languages."""
    import json
    rows = _timed_rows(["Hello", "How are you?"])
    _setup_plan_item_mocks(monkeypatch, rows, proj_meta={"target_language": "Greek", "glossary": {"terms": []}})

    bt = BatchTranslator()
    plan_el, _ = bt._plan_item(
        {"id": "p1", "project_name": "ShowA", "episode_name": "E01"},
        {"tm_enabled": False},
    )
    assert plan_el is not None
    assert plan_el.target_code == "el"
    assert plan_el.target_name == "Greek"

    plan_es, _ = bt._plan_item(
        {
            "id": "p2",
            "project_name": "ShowA",
            "episode_name": "E01",
            "lang": "es",
            "options": json.dumps({"target_language_name": "Spanish"}),
        },
        {"tm_enabled": False},
    )
    assert plan_es is not None
    assert plan_es.target_code == "es"
    assert plan_es.target_name == "Spanish"


def test_apply_scene_threads_source_and_language_context_into_parser():
    """BatchTranslator._apply_scene passes source_lines, target_lang, and target_lang_code
    to parse_structured so Greek/non-Greek sanitization rules and source-arrow guards work."""
    import json

    # 1. Greek target: '?' converts to ';' and legitimate source arrow stays intact
    greek_rows = _timed_rows(["How are you?", "Route A -> Route B"])
    greek_plan = _ItemPlan(
        item={"id": "g1", "project_name": "TP", "episode_name": "E01"},
        rows=greek_rows,
        target_code="el",
        target_name="Greek",
        is_primary=True,
        n_scenes=1,
    )
    greek_req = _req(0, 2)
    greek_resp = json.dumps({
        "lines": [
            {"i": 1, "t": "Πώς είσαι?"},
            {"i": 2, "t": "Route A -> Διαδρομή Β"},
        ]
    })
    BatchTranslator._apply_scene(greek_plan, greek_req, greek_resp)
    assert greek_rows[0]["translated"] == "Πώς είσαι;"
    assert greek_rows[0]["translations"]["el"] == "Πώς είσαι;"
    assert greek_rows[1]["translated"] == "Route A -> Διαδρομή Β"
    assert greek_rows[1]["translations"]["el"] == "Route A -> Διαδρομή Β"

    # 2. Spanish target: 'ES:' prefix is stripped, while 'EL:' is preserved
    spanish_rows = _timed_rows(["Hello world", "Sector 7"])
    spanish_plan = _ItemPlan(
        item={"id": "s1", "project_name": "TP", "episode_name": "E01", "lang": "es"},
        rows=spanish_rows,
        target_code="es",
        target_name="Spanish",
        is_primary=True,
        n_scenes=1,
    )
    spanish_req = _req(0, 2)
    spanish_resp = json.dumps({
        "lines": [
            {"i": 1, "t": "ES: Hola mundo"},
            {"i": 2, "t": "EL: sector 7"},
        ]
    })
    BatchTranslator._apply_scene(spanish_plan, spanish_req, spanish_resp)
    assert spanish_rows[0]["translated"] == "Hola mundo"
    assert spanish_rows[0]["translations"]["es"] == "Hola mundo"
    assert spanish_rows[1]["translated"] == "EL: sector 7"
    assert spanish_rows[1]["translations"]["es"] == "EL: sector 7"


# ---------------------------------------------------------------------------
# Explicit Gemini context caching & grouped prefix fallback tests
# ---------------------------------------------------------------------------


def test_inline_request_with_cached_content_omits_system_instruction_and_injects_request_rules():
    """When cache_name is set, _to_inline_request sets cached_content, omits system_instruction,
    injects _SOURCE_ECHO_RULE/_NEW_TERMS_RULE before '1|', and parses responses identically."""
    import json
    from services.prompt_assembler import (
        _NEW_TERMS_RULE,
        _SOURCE_ECHO_RULE,
        assemble_episode_request,
        compile_bible,
    )
    from utils.structured_output import (
        VerifiedEpisodeTranslationResponse,
        parse_new_terms,
        parse_structured,
    )

    proj_meta = {"show_name": "GreekShow", "target_language": "Greek", "glossary": {"terms": []}}
    bible = compile_bible("", proj_meta, "gemini-3.1-flash-lite", target_language="Greek", explicit_cache=True)
    lines = [
        {"original": "Hello there friend"},
        {"original": "Watch out for Excalibur"},
    ]
    req = assemble_episode_request(
        bible,
        lines,
        [0, 1],
        collect_new_terms=True,
        force_echo=True,
    )
    assert req.verify_echo is True
    assert _SOURCE_ECHO_RULE.strip() in req.request_rules
    assert _NEW_TERMS_RULE.strip() in req.request_rules

    cached_inline = BatchTranslator._to_inline_request(
        req, "gemini-3.1-flash-lite", cache_name="cachedContents/greek-1"
    )
    assert cached_inline.config.cached_content == "cachedContents/greek-1"
    assert cached_inline.config.system_instruction is None
    assert cached_inline.config.response_mime_type == "application/json"
    assert cached_inline.config.response_schema is VerifiedEpisodeTranslationResponse

    cached_prompt = cached_inline.contents[0].parts[0].text
    cue_pos = cached_prompt.index("1| ")
    assert _SOURCE_ECHO_RULE.strip() in cached_prompt[:cue_pos]
    assert _NEW_TERMS_RULE.strip() in cached_prompt[:cue_pos]

    # Uncached request keeps inline system_instruction and does not duplicate rules in user prompt.
    uncached_inline = BatchTranslator._to_inline_request(req, "gemini-3.1-flash-lite")
    assert uncached_inline.config.cached_content is None
    assert uncached_inline.config.system_instruction == req.system_instruction
    assert uncached_inline.contents[0].parts[0].text == req.prompt

    # Structured output parsing & new_terms extraction behave identically.
    payload = json.dumps({
        "lines": [
            {"i": 1, "s": "Hello there friend", "t": "Γεια σου φίλε"},
            {"i": 2, "s": "Watch out for Excalibur", "t": "Πρόσεχε το Εξκάλιμπερ"},
        ],
        "new_terms": [{"term": "Excalibur", "translation": "Εξκάλιμπερ", "type": "other"}],
    })
    parsed = parse_structured(payload, expected_count=2, source_lines=[l["original"] for l in lines])
    assert [p["text"] for p in parsed] == ["Γεια σου φίλε", "Πρόσεχε το Εξκάλιμπερ"]
    terms = parse_new_terms(payload)
    assert len(terms) == 1 and terms[0]["term"] == "Excalibur"

    rows = _timed_rows(["Hello there friend", "Watch out for Excalibur"])
    plan = _ItemPlan(
        item={"id": "c1", "project_name": "GreekShow", "episode_name": "E01"},
        rows=rows,
        target_code="el",
        target_name="Greek",
        is_primary=True,
        n_scenes=1,
    )
    BatchTranslator._apply_scene(plan, req, payload)
    assert rows[0]["translated"] == "Γεια σου φίλε"
    assert rows[1]["translated"] == "Πρόσεχε το Εξκάλιμπερ"


def test_run_once_resolves_explicit_cache_once_per_group_embeds_large_glossary_and_attaches_handle(monkeypatch):
    """Multi-episode Greek project with >60 glossary terms resolves one explicit cache handle per
    (project, target_code, model), embeds the full glossary in the cache, omits per-scene priority
    glossary, and attaches cached_content with batch TTL floor and expiry margin."""
    import asyncio
    import json
    import sys
    import types
    from services import batch_translator as bt_mod
    from services.prompt_assembler import _NEW_TERMS_RULE

    glossary_terms = [
        {"term": f"HeroTerm{i}", "translation": f"Όρος{i}", "type": "person"}
        for i in range(80)
    ]
    proj_meta = {
        "show_name": "BigGreekShow",
        "target_language": "Greek",
        "glossary": {"terms": glossary_terms},
        "context_guide": "Epic drama guide.",
    }
    episodes = {
        "E01": _timed_rows(["HeroTerm0 arrives.", "HeroTerm1 speaks."]),
        "E02": _timed_rows(["HeroTerm79 departs.", "Goodnight everyone."]),
    }

    monkeypatch.setattr(
        bt_mod.storage,
        "load_episode",
        lambda p, e: {"data": [dict(r, translations=dict(r["translations"])) for r in episodes[e]]},
    )
    monkeypatch.setattr(bt_mod.storage, "load_project_metadata", lambda p: dict(proj_meta))
    monkeypatch.setattr(bt_mod.storage, "load_resolved_project_metadata", lambda p: dict(proj_meta))
    monkeypatch.setattr(bt_mod.storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(bt_mod.storage, "save_episode", lambda *a, **kw: None)
    monkeypatch.setattr(bt_mod.storage, "get_project_line_frequencies", lambda p: {})

    cache_calls = []

    async def fake_get_or_create_cache_async(meta, model_name, system_instruction, **kwargs):
        cache_calls.append({
            "model_name": model_name,
            "system_instruction": system_instruction,
            "kwargs": kwargs,
        })
        return "cachedContents/big-greek-el", {
            **meta,
            "context_cache_name": "cachedContents/big-greek-el",
        }

    monkeypatch.setattr("utils.cache_manager.get_or_create_cache_async", fake_get_or_create_cache_async)

    class FakeQueue:
        def __init__(self):
            self.updated = []
            self.repended = []

        def claim_backlog_window(self, n):
            return [
                {"id": "g1", "project_name": "BigGreekShow", "episode_name": "E01"},
                {"id": "g2", "project_name": "BigGreekShow", "episode_name": "E02"},
            ]

        def repend(self, item_id):
            self.repended.append(item_id)

        def update_status(self, item_id, **kwargs):
            self.updated.append((item_id, kwargs))

    bt = BatchTranslator()
    bt.queue = FakeQueue()
    monkeypatch.setattr(bt, "_over_budget", lambda cfg: False)
    monkeypatch.setattr("services.engine_policy.takes_queue", lambda engine, cfg: True)

    async def fast_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    submitted_src = []

    class FakeBatches:
        def create(self, model, src):
            submitted_src.extend(src)
            return types.SimpleNamespace(name="batches/cached-1")

        def get(self, name):
            return types.SimpleNamespace(
                name=name,
                state="JOB_STATE_SUCCEEDED",
                dest=types.SimpleNamespace(
                    inlined_responses=[
                        types.SimpleNamespace(
                            response=types.SimpleNamespace(
                                text=json.dumps({"lines": [{"i": 1, "t": "Ο Όρος0 φτάνει."}, {"i": 2, "t": "Ο Όρος1 μιλάει."}], "new_terms": []})
                            )
                        ),
                        types.SimpleNamespace(
                            response=types.SimpleNamespace(
                                text=json.dumps({"lines": [{"i": 1, "t": "Ο Όρος79 φεύγει."}, {"i": 2, "t": "Καληνύχτα σε όλους."}], "new_terms": []})
                            )
                        ),
                    ]
                ),
            )

    class FakeClient:
        def __init__(self):
            self.batches = FakeBatches()

    from google.genai import types as real_genai_types
    fake_genai = types.SimpleNamespace(Client=FakeClient, types=real_genai_types)
    fake_google = sys.modules.get("google") or types.ModuleType("google")
    monkeypatch.setattr(fake_google, "genai", fake_genai, raising=False)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)

    cfg = {
        "batch_api_enabled": True,
        "queue_worker_paused": False,
        "tm_enabled": False,
        "context_cache_enabled": True,
        "context_cache_ttl_seconds": 3600,
        "batch_cache_ttl_seconds": 21600,
        "batch_cache_expiry_margin_seconds": 5400,
        "default_translation_model": "gemini-flash-lite-latest",
    }

    applied = asyncio.run(bt.run_once(cfg))
    assert applied == 2
    assert bt.queue.repended == []
    assert len(cache_calls) == 1
    assert cache_calls[0]["kwargs"]["ttl_seconds"] == 21600
    assert cache_calls[0]["kwargs"]["expiry_margin_seconds"] == 5400
    assert cache_calls[0]["kwargs"]["project_name"] == "BigGreekShow"
    # Full 80-term glossary embedded inside explicit cache system_instruction
    assert "HeroTerm79|Όρος79" in cache_calls[0]["system_instruction"]

    assert len(submitted_src) == 2
    for inline_req in submitted_src:
        assert inline_req.config.cached_content == "cachedContents/big-greek-el"
        assert inline_req.config.system_instruction is None
        prompt_text = inline_req.contents[0].parts[0].text
        assert "Priority glossary for this scene:" not in prompt_text
        assert _NEW_TERMS_RULE.strip() in prompt_text[: prompt_text.index("1| ")]


def test_run_once_skips_cold_cache_for_single_item_group_unless_warm_or_configured(monkeypatch):
    """Single-item projects do not create a new long-TTL explicit cache unless a warm cache
    already exists or batch_cache_min_items=1 is explicitly configured."""
    import asyncio
    import json
    import sys
    import types
    from datetime import datetime, timedelta, timezone
    from services import batch_translator as bt_mod
    from services.prompt_assembler import compile_bible
    from utils.cache_manager import _make_slot_key

    base_meta = {
        "show_name": "SoloGreek",
        "target_language": "Greek",
        "glossary": {"terms": []},
        "context_guide": "Guide.",
    }
    ep_rows = _timed_rows(["Hello world.", "How are you?"])

    current_meta = {}
    monkeypatch.setattr(
        bt_mod.storage,
        "load_episode",
        lambda p, e: {"data": [dict(r, translations=dict(r["translations"])) for r in ep_rows]},
    )
    monkeypatch.setattr(bt_mod.storage, "load_project_metadata", lambda p: dict(current_meta))
    monkeypatch.setattr(bt_mod.storage, "load_resolved_project_metadata", lambda p: dict(current_meta))
    monkeypatch.setattr(bt_mod.storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(bt_mod.storage, "save_episode", lambda *a, **kw: None)

    cache_calls = []

    async def fake_get_or_create_cache_async(meta, model_name, system_instruction, **kwargs):
        cache_calls.append((model_name, kwargs))
        return "cachedContents/solo-warm", meta

    monkeypatch.setattr("utils.cache_manager.get_or_create_cache_async", fake_get_or_create_cache_async)

    async def fast_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    monkeypatch.setattr("services.engine_policy.takes_queue", lambda engine, cfg: True)

    def _run(extra_cfg):
        submitted = []

        class FakeQueue:
            def claim_backlog_window(self, n):
                return [{"id": "s1", "project_name": "SoloGreek", "episode_name": "E01"}]

            def repend(self, item_id):
                pass

            def update_status(self, item_id, **kwargs):
                pass

        class FakeBatches:
            def create(self, model, src):
                submitted.extend(src)
                return types.SimpleNamespace(name="batches/solo")

            def get(self, name):
                return types.SimpleNamespace(
                    name=name,
                    state="JOB_STATE_SUCCEEDED",
                    dest=types.SimpleNamespace(
                        inlined_responses=[
                            types.SimpleNamespace(
                                response=types.SimpleNamespace(
                                    text=json.dumps({"lines": [{"i": 1, "t": "Γεια."}, {"i": 2, "t": "Πώς είσαι;"}]})
                                )
                            )
                        ]
                    ),
                )

        class FakeClient:
            def __init__(self):
                self.batches = FakeBatches()

        from google.genai import types as real_genai_types
        fake_genai = types.SimpleNamespace(Client=FakeClient, types=real_genai_types)
        fake_google = sys.modules.get("google") or types.ModuleType("google")
        monkeypatch.setattr(fake_google, "genai", fake_genai, raising=False)
        monkeypatch.setitem(sys.modules, "google.genai", fake_genai)

        bt = BatchTranslator()
        bt.queue = FakeQueue()
        monkeypatch.setattr(bt, "_over_budget", lambda cfg: False)
        cfg = {
            "batch_api_enabled": True,
            "queue_worker_paused": False,
            "tm_enabled": False,
            "context_cache_enabled": True,
            "default_translation_model": "gemini-flash-lite-latest",
            **extra_cfg,
        }
        applied = asyncio.run(bt.run_once(cfg))
        assert applied == 1
        return submitted[0]

    # 1. Cold single-item group (default batch_cache_min_items=2): no cache created, inline system_instruction.
    current_meta.clear()
    current_meta.update(base_meta)
    cache_calls.clear()
    req_cold = _run({})
    assert cache_calls == []
    assert req_cold.config.cached_content is None
    assert req_cold.config.system_instruction

    # 2. Single-item group with batch_cache_min_items=1: creates/resolves cache.
    cache_calls.clear()
    req_opt_in = _run({"batch_cache_min_items": 1})
    assert len(cache_calls) == 1
    assert req_opt_in.config.cached_content == "cachedContents/solo-warm"
    assert req_opt_in.config.system_instruction is None

    # 3. Single-item group with warm active cache slot in project_meta: reuses warm cache even with min_items=2.
    bible = compile_bible("", base_meta, "gemini-flash-lite-latest", target_language="Greek", explicit_cache=True)
    slot_key = _make_slot_key("gemini-flash-lite-latest", "Greek", bible.structured)
    far_expiry = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
    current_meta.clear()
    current_meta.update({
        **base_meta,
        "context_cache_slots": {
            slot_key: {
                "name": "cachedContents/solo-warm",
                "fingerprint": bible.fingerprint,
                "expiry": far_expiry,
            }
        },
    })
    cache_calls.clear()
    req_warm = _run({"batch_cache_min_items": 2})
    assert len(cache_calls) == 1
    assert req_warm.config.cached_content == "cachedContents/solo-warm"
    assert req_warm.config.system_instruction is None


def test_run_once_groups_mixed_projects_contiguously_and_preserves_index_aligned_correlation(monkeypatch):
    """Interleaved mixed-project items are grouped and sorted by (project, target_code, model)
    before building ordered and src, and index-aligned responses map back to the exact episodes."""
    import asyncio
    import sys
    import types
    from services import batch_translator as bt_mod
    from services.prompt_assembler import Bible

    episodes = {
        ("ShowB", "E01"): _timed_rows(["TOKEN_B1"]),
        ("ShowA", "E01"): _timed_rows(["TOKEN_A1"]),
        ("ShowB", "E02"): _timed_rows(["TOKEN_B2"]),
        ("ShowA", "E02"): _timed_rows(["TOKEN_A2"]),
        ("ShowA", "E03"): _timed_rows(["TOKEN_A3_FR"]),
    }
    saved = {}

    monkeypatch.setattr(
        bt_mod.storage,
        "load_episode",
        lambda p, e: {"data": [dict(r, translations=dict(r["translations"])) for r in episodes[(p, e)]]},
    )
    monkeypatch.setattr(
        bt_mod.storage,
        "load_project_metadata",
        lambda p: {"target_language": "Greek", "glossary": {"terms": []}},
    )
    monkeypatch.setattr(bt_mod.storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(
        bt_mod.storage,
        "save_episode",
        lambda p, e, rows, meta, **kw: saved.__setitem__((p, e), [dict(r) for r in rows]),
    )
    monkeypatch.setattr(
        bt_mod,
        "compile_bible",
        lambda project, proj_meta, model, target_language=None, explicit_cache=False: Bible(
            project_name=project,
            target_language=target_language or "Greek",
            system_instruction=f"SYS::{project}::{target_language}::{model}",
            fingerprint=f"fp-{project}-{target_language}",
            glossary={"terms": []},
            structured=False,
            model_name=model,
        ),
    )

    # Interleaved raw queue order
    raw_items = [
        {"id": "b1", "project_name": "ShowB", "episode_name": "E01"},
        {"id": "a1", "project_name": "ShowA", "episode_name": "E01"},
        {"id": "b2", "project_name": "ShowB", "episode_name": "E02"},
        {"id": "a2", "project_name": "ShowA", "episode_name": "E02"},
        {"id": "a3", "project_name": "ShowA", "episode_name": "E03", "lang": "fr", "options": '{"target_language_name": "French"}'},
    ]

    class FakeQueue:
        def __init__(self):
            self.updated = []
            self.repended = []

        def claim_backlog_window(self, n):
            return list(raw_items)

        def repend(self, item_id):
            self.repended.append(item_id)

        def update_status(self, item_id, **kwargs):
            self.updated.append((item_id, kwargs))

    submitted_src = []

    class FakeBatches:
        def create(self, model, src):
            submitted_src.extend(src)
            return types.SimpleNamespace(name="batches/grouped")

        def get(self, name):
            # Echo back the exact prompt token so any misattribution fails immediately.
            responses = []
            for req in submitted_src:
                prompt_text = req.contents[0].parts[0].text
                token = next(
                    tok for tok in ("TOKEN_A1", "TOKEN_A2", "TOKEN_A3_FR", "TOKEN_B1", "TOKEN_B2")
                    if tok in prompt_text
                )
                responses.append(
                    types.SimpleNamespace(response=types.SimpleNamespace(text=f"1| TR_{token}"))
                )
            return types.SimpleNamespace(
                name=name,
                state="JOB_STATE_SUCCEEDED",
                dest=types.SimpleNamespace(inlined_responses=responses),
            )

    class FakeClient:
        def __init__(self):
            self.batches = FakeBatches()

    from google.genai import types as real_genai_types
    fake_genai = types.SimpleNamespace(Client=FakeClient, types=real_genai_types)
    fake_google = sys.modules.get("google") or types.ModuleType("google")
    monkeypatch.setattr(fake_google, "genai", fake_genai, raising=False)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)

    async def fast_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    monkeypatch.setattr("services.engine_policy.takes_queue", lambda engine, cfg: True)

    bt = BatchTranslator()
    bt.queue = FakeQueue()
    monkeypatch.setattr(bt, "_over_budget", lambda cfg: False)

    applied = asyncio.run(bt.run_once({
        "batch_api_enabled": True,
        "queue_worker_paused": False,
        "tm_enabled": False,
        "context_cache_enabled": False,
        "default_translation_model": "gemini-flash-lite-latest",
    }))
    assert applied == 5
    assert bt.queue.repended == []

    # Verify contiguous (project, target_code, model) grouping in submitted src
    submitted_tokens = [
        next(
            tok for tok in ("TOKEN_A1", "TOKEN_A2", "TOKEN_A3_FR", "TOKEN_B1", "TOKEN_B2")
            if tok in req.contents[0].parts[0].text
        )
        for req in submitted_src
    ]
    assert submitted_tokens == ["TOKEN_A1", "TOKEN_A2", "TOKEN_A3_FR", "TOKEN_B1", "TOKEN_B2"]
    assert all(req.config.cached_content is None for req in submitted_src)

    # Verify index-aligned responses landed on the exact right episodes
    assert saved[("ShowA", "E01")][0]["translations"]["el"] == "TR_TOKEN_A1"
    assert saved[("ShowA", "E02")][0]["translations"]["el"] == "TR_TOKEN_A2"
    assert saved[("ShowA", "E03")][0]["translations"]["fr"] == "TR_TOKEN_A3_FR"
    assert saved[("ShowB", "E01")][0]["translations"]["el"] == "TR_TOKEN_B1"
    assert saved[("ShowB", "E02")][0]["translations"]["el"] == "TR_TOKEN_B2"


def test_run_once_stale_cache_on_submit_invalidates_slot_and_retries_uncached(monkeypatch):
    """If client.batches.create fails with a stale-cache error, run_once invalidates the stale
    slot, rebuilds uncached inline requests with system_instruction restored, and retries once."""
    import asyncio
    import json
    import sys
    import types
    from services import batch_translator as bt_mod
    from services.prompt_assembler import _NEW_TERMS_RULE

    proj_meta = {
        "show_name": "StaleShow",
        "target_language": "Greek",
        "glossary": {"terms": []},
        "context_guide": "Guide.",
    }
    episodes = {
        "E01": _timed_rows(["Hello one."]),
        "E02": _timed_rows(["Hello two."]),
    }

    monkeypatch.setattr(
        bt_mod.storage,
        "load_episode",
        lambda p, e: {"data": [dict(r, translations=dict(r["translations"])) for r in episodes[e]]},
    )
    monkeypatch.setattr(bt_mod.storage, "load_project_metadata", lambda p: dict(proj_meta))
    monkeypatch.setattr(bt_mod.storage, "load_resolved_project_metadata", lambda p: dict(proj_meta))
    monkeypatch.setattr(bt_mod.storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(bt_mod.storage, "save_episode", lambda *a, **kw: None)

    async def fake_get_or_create_cache_async(meta, model_name, system_instruction, **kwargs):
        return "cachedContents/expired-99", {
            **meta,
            "context_cache_name": "cachedContents/expired-99",
        }

    invalidated_slots = []
    persisted_slots = []

    def spy_invalidate_slot(meta, model_name, **kwargs):
        invalidated_slots.append((model_name, kwargs))
        return meta

    async def spy_persist_cache(project, meta, slot_key=None, **kwargs):
        persisted_slots.append((project, slot_key))

    monkeypatch.setattr("utils.cache_manager.get_or_create_cache_async", fake_get_or_create_cache_async)
    monkeypatch.setattr("utils.cache_manager.invalidate_cache_slot", spy_invalidate_slot)
    monkeypatch.setattr("utils.cache_manager.persist_cache_metadata_async", spy_persist_cache)

    create_attempts = []

    class FakeBatches:
        def create(self, model, src):
            create_attempts.append(list(src))
            if len(create_attempts) == 1:
                raise RuntimeError("404 NOT_FOUND: CachedContent cachedContents/expired-99 not found")
            return types.SimpleNamespace(name="batches/uncached-retry")

        def get(self, name):
            return types.SimpleNamespace(
                name=name,
                state="JOB_STATE_SUCCEEDED",
                dest=types.SimpleNamespace(
                    inlined_responses=[
                        types.SimpleNamespace(
                            response=types.SimpleNamespace(
                                text=json.dumps({"lines": [{"i": 1, "t": "Γεια ένα."}], "new_terms": []})
                            )
                        ),
                        types.SimpleNamespace(
                            response=types.SimpleNamespace(
                                text=json.dumps({"lines": [{"i": 1, "t": "Γεια δύο."}], "new_terms": []})
                            )
                        ),
                    ]
                ),
            )

    class FakeClient:
        def __init__(self):
            self.batches = FakeBatches()

    from google.genai import types as real_genai_types
    fake_genai = types.SimpleNamespace(Client=FakeClient, types=real_genai_types)
    fake_google = sys.modules.get("google") or types.ModuleType("google")
    monkeypatch.setattr(fake_google, "genai", fake_genai, raising=False)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)

    async def fast_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    monkeypatch.setattr("services.engine_policy.takes_queue", lambda engine, cfg: True)

    class FakeQueue:
        def __init__(self):
            self.updated = []
            self.repended = []

        def claim_backlog_window(self, n):
            return [
                {"id": "st1", "project_name": "StaleShow", "episode_name": "E01"},
                {"id": "st2", "project_name": "StaleShow", "episode_name": "E02"},
            ]

        def repend(self, item_id):
            self.repended.append(item_id)

        def update_status(self, item_id, **kwargs):
            self.updated.append((item_id, kwargs))

    bt = BatchTranslator()
    bt.queue = FakeQueue()
    monkeypatch.setattr(bt, "_over_budget", lambda cfg: False)

    applied = asyncio.run(bt.run_once({
        "batch_api_enabled": True,
        "queue_worker_paused": False,
        "tm_enabled": False,
        "context_cache_enabled": True,
        "default_translation_model": "gemini-flash-lite-latest",
    }))
    assert applied == 2
    assert bt.queue.repended == []
    assert len(create_attempts) == 2

    # First attempt attached the explicit cache; second retried uncached with inline system_instruction.
    assert all(r.config.cached_content == "cachedContents/expired-99" for r in create_attempts[0])
    assert all(r.config.system_instruction is None for r in create_attempts[0])
    assert all(r.config.cached_content is None for r in create_attempts[1])
    assert all(r.config.system_instruction and _NEW_TERMS_RULE.strip() in r.config.system_instruction for r in create_attempts[1])
    assert all(_NEW_TERMS_RULE.strip() not in r.contents[0].parts[0].text for r in create_attempts[1])

    # Stale cache slot was invalidated and persisted.
    assert len(invalidated_slots) == 1
    assert invalidated_slots[0][1]["stale_cache_name"] == "cachedContents/expired-99"
    assert len(persisted_slots) == 1 and persisted_slots[0][0] == "StaleShow"


def test_run_once_large_glossary_falls_back_to_uncached_when_cache_setup_returns_none(monkeypatch):
    """When get_or_create_cache_async returns None for a >60-term project, BatchTranslator
    recompiles with explicit_cache=False so system_instruction stays capped and per-chunk
    priority glossary is included in user prompts."""
    import asyncio
    import json
    import sys
    import types
    from services import batch_translator as bt_mod

    glossary_terms = [
        {"term": f"GTerm{i}", "translation": f"ΓΌρος{i}", "type": "person"}
        for i in range(80)
    ]
    proj_meta = {
        "show_name": "FallbackShow",
        "target_language": "Greek",
        "glossary": {"terms": glossary_terms},
        "context_guide": "Guide.",
    }
    episodes = {
        "E01": _timed_rows(["GTerm0 enters."]),
        "E02": _timed_rows(["GTerm79 leaves."]),
    }

    monkeypatch.setattr(
        bt_mod.storage,
        "load_episode",
        lambda p, e: {"data": [dict(r, translations=dict(r["translations"])) for r in episodes[e]]},
    )
    monkeypatch.setattr(bt_mod.storage, "load_project_metadata", lambda p: dict(proj_meta))
    monkeypatch.setattr(bt_mod.storage, "load_resolved_project_metadata", lambda p: dict(proj_meta))
    monkeypatch.setattr(bt_mod.storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(bt_mod.storage, "save_episode", lambda *a, **kw: None)

    async def fake_cache_none(meta, model_name, system_instruction, **kwargs):
        return None, meta

    monkeypatch.setattr("utils.cache_manager.get_or_create_cache_async", fake_cache_none)

    submitted_src = []

    class FakeBatches:
        def create(self, model, src):
            submitted_src.extend(src)
            return types.SimpleNamespace(name="batches/fallback")

        def get(self, name):
            return types.SimpleNamespace(
                name=name,
                state="JOB_STATE_SUCCEEDED",
                dest=types.SimpleNamespace(
                    inlined_responses=[
                        types.SimpleNamespace(
                            response=types.SimpleNamespace(
                                text=json.dumps({"lines": [{"i": 1, "t": "Ο ΓΌρος0 μπαίνει."}], "new_terms": []})
                            )
                        ),
                        types.SimpleNamespace(
                            response=types.SimpleNamespace(
                                text=json.dumps({"lines": [{"i": 1, "t": "Ο ΓΌρος79 φεύγει."}], "new_terms": []})
                            )
                        ),
                    ]
                ),
            )

    class FakeClient:
        def __init__(self):
            self.batches = FakeBatches()

    from google.genai import types as real_genai_types
    fake_genai = types.SimpleNamespace(Client=FakeClient, types=real_genai_types)
    fake_google = sys.modules.get("google") or types.ModuleType("google")
    monkeypatch.setattr(fake_google, "genai", fake_genai, raising=False)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)

    async def fast_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    monkeypatch.setattr("services.engine_policy.takes_queue", lambda engine, cfg: True)

    class FakeQueue:
        def claim_backlog_window(self, n):
            return [
                {"id": "fb1", "project_name": "FallbackShow", "episode_name": "E01"},
                {"id": "fb2", "project_name": "FallbackShow", "episode_name": "E02"},
            ]

        def repend(self, item_id):
            pass

        def update_status(self, item_id, **kwargs):
            pass

    bt = BatchTranslator()
    bt.queue = FakeQueue()
    monkeypatch.setattr(bt, "_over_budget", lambda cfg: False)

    applied = asyncio.run(bt.run_once({
        "batch_api_enabled": True,
        "queue_worker_paused": False,
        "tm_enabled": False,
        "context_cache_enabled": True,
        "default_translation_model": "gemini-flash-lite-latest",
    }))
    assert applied == 2
    assert len(submitted_src) == 2
    for inline_req in submitted_src:
        assert inline_req.config.cached_content is None
        assert "GTerm0|" not in inline_req.config.system_instruction
        assert "Priority glossary for this scene:" in inline_req.contents[0].parts[0].text
    assert "GTerm0 -> ΓΌρος0" in submitted_src[0].contents[0].parts[0].text
    assert "GTerm79 -> ΓΌρος79" in submitted_src[1].contents[0].parts[0].text


def _make_poll_test_bt(monkeypatch, fake_batches, model="gemini-2.5-flash"):
    import asyncio
    from types import SimpleNamespace
    from utils.rate_limiter import RateLimiter

    limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name=model, notify_concurrency=False)
    monkeypatch.setattr("utils.rate_limiter.batch_per_model_rate_limiter.get_limiter", lambda m: limiter)

    class FakeQueue:
        def __init__(self):
            self.updated = []
            self.repended = []

        def claim_backlog_window(self, n):
            return [{"id": "b1", "project_name": "ShowA", "episode_name": "E01", "attempts": 1}]

        def repend(self, item_id):
            self.repended.append(item_id)

        def update_status(self, item_id, **kwargs):
            self.updated.append((item_id, kwargs))

    bt = BatchTranslator()
    bt.queue = FakeQueue()
    plan = _ItemPlan(
        item={"id": "b1", "project_name": "ShowA", "episode_name": "E01", "attempts": 1},
        rows=[{"original": "Hello", "translated": "", "translations": {}}],
        target_code="el",
        is_primary=True,
        n_scenes=1,
        model=model,
    )
    req = TranslationRequest(
        system_instruction="SYS",
        prompt="1| Hello",
        response_schema=None,
        expected_count=1,
        structured=False,
        index_map=[0],
    )

    async def fast_sleep(_):
        return None

    class FakeClient:
        def __init__(self):
            self.batches = fake_batches

    import google.genai as real_genai
    monkeypatch.setattr(real_genai, "Client", FakeClient)
    monkeypatch.setattr(bt, "_over_budget", lambda cfg: False)
    monkeypatch.setattr(bt, "_plan_item", lambda it, cfg: (plan, [req]))
    monkeypatch.setattr(bt, "_write_target", lambda p, s: 0)
    monkeypatch.setattr("services.engine_policy.takes_queue", lambda engine, cfg: True)
    monkeypatch.setattr("services.batch_translator.asyncio.sleep", fast_sleep)
    return bt


def test_poll_consecutive_errors_hit_cap_and_repend(monkeypatch):
    """Persistent retryable poll errors hit batch_poll_max_consecutive_errors and re-pend immediately."""
    import asyncio
    from types import SimpleNamespace

    get_calls = {"n": 0}

    class FakeBatches:
        def create(self, model, src):
            return SimpleNamespace(name="batches/poll-cap")

        def get(self, name):
            get_calls["n"] += 1
            raise RuntimeError("503 Service Unavailable")

    bt = _make_poll_test_bt(monkeypatch, FakeBatches())
    applied = asyncio.run(
        bt.run_once({
            "batch_api_enabled": True,
            "queue_worker_paused": False,
            "batch_poll_max_consecutive_errors": 3,
        })
    )

    assert applied == 0
    assert get_calls["n"] == 3
    assert bt.queue.repended == ["b1"]
    assert bt.queue.updated == []


def test_poll_transient_error_resets_counter_on_valid_status(monkeypatch):
    """A valid batches.get response resets the consecutive error counter so the job completes."""
    import asyncio
    from types import SimpleNamespace

    get_calls = {"n": 0}

    class FakeBatches:
        def create(self, model, src):
            return SimpleNamespace(name="batches/poll-reset")

        def get(self, name):
            get_calls["n"] += 1
            if get_calls["n"] in (1, 2, 4, 5):
                raise RuntimeError("503 Service Unavailable")
            if get_calls["n"] == 3:
                return SimpleNamespace(name=name, state="JOB_STATE_RUNNING")
            return SimpleNamespace(
                name=name,
                state="JOB_STATE_SUCCEEDED",
                dest=SimpleNamespace(
                    inlined_responses=[
                        SimpleNamespace(response=SimpleNamespace(text="1| Γεια"))
                    ]
                ),
            )

    bt = _make_poll_test_bt(monkeypatch, FakeBatches())
    applied = asyncio.run(
        bt.run_once({
            "batch_api_enabled": True,
            "queue_worker_paused": False,
            "batch_poll_max_consecutive_errors": 3,
        })
    )

    assert applied == 1
    assert get_calls["n"] == 6
    assert bt.queue.repended == []
    assert len(bt.queue.updated) == 1
    assert bt.queue.updated[0][1]["status"] == "completed"


def test_poll_non_retryable_4xx_exits_immediately_and_repends(monkeypatch):
    """Non-retryable 4xx poll errors (400, 401, 403, 404) exit on the first failure and re-pend."""
    import asyncio
    from types import SimpleNamespace

    class CodedError(RuntimeError):
        def __init__(self, code, msg):
            super().__init__(msg)
            self.code = code

    errors = [
        CodedError(400, "Invalid argument"),
        RuntimeError("401 UNAUTHENTICATED: API key invalid"),
        RuntimeError("403 PERMISSION_DENIED: forbidden"),
        RuntimeError("404 NOT_FOUND: batch job missing"),
    ]

    for exc in errors:
        get_calls = {"n": 0}

        class FakeBatches:
            def create(self, model, src):
                return SimpleNamespace(name="batches/poll-4xx")

            def get(self, name):
                get_calls["n"] += 1
                raise exc

        bt = _make_poll_test_bt(monkeypatch, FakeBatches())
        applied = asyncio.run(
            bt.run_once({
                "batch_api_enabled": True,
                "queue_worker_paused": False,
                "batch_poll_max_consecutive_errors": 5,
            })
        )

        assert applied == 0
        assert get_calls["n"] == 1
        assert bt.queue.repended == ["b1"]


def test_poll_wall_clock_timeout_exits_and_repends(monkeypatch):
    """Exceeding batch_max_wait_seconds exits the poll loop and re-pends claimed items."""
    import asyncio
    from types import SimpleNamespace
    from services import batch_translator as bt_mod

    get_calls = {"n": 0}
    clock = {"now": 1000.0}

    def fake_monotonic():
        return clock["now"]

    async def advancing_sleep(seconds):
        clock["now"] += seconds

    class FakeBatches:
        def create(self, model, src):
            return SimpleNamespace(name="batches/poll-timeout")

        def get(self, name):
            get_calls["n"] += 1
            return SimpleNamespace(name=name, state="JOB_STATE_RUNNING")

    bt = _make_poll_test_bt(monkeypatch, FakeBatches())
    monkeypatch.setattr(bt_mod.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(bt_mod.asyncio, "sleep", advancing_sleep)

    applied = asyncio.run(
        bt.run_once({
            "batch_api_enabled": True,
            "queue_worker_paused": False,
            "batch_poll_seconds": 30,
            "batch_max_wait_seconds": 60,
        })
    )

    assert applied == 0
    assert get_calls["n"] == 2
    assert bt.queue.repended == ["b1"]


def test_concurrent_planning_and_finalization_bounded_threadsafe_and_deterministic(monkeypatch):
    """Planning and finalization run with bounded concurrency, preserve deterministic request order,
    and protect _WindowContext caches so shared resources load once per key."""
    import asyncio
    import threading
    import time
    from types import SimpleNamespace
    import utils.glossary_judgment as gj_mod
    import utils.translation_memory as tm_mod
    from services import batch_translator as bt_mod
    from services.prompt_assembler import Bible
    from utils.rate_limiter import RateLimiter

    limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name="gemini-2.5-flash", notify_concurrency=False)
    monkeypatch.setattr("utils.rate_limiter.batch_per_model_rate_limiter.get_limiter", lambda m: limiter)

    items = [
        {"id": "i1", "project_name": "ShowA", "episode_name": "E01"},
        {"id": "i2", "project_name": "ShowA", "episode_name": "E02"},
        {"id": "i3", "project_name": "ShowB", "episode_name": "E01"},
        {"id": "i4", "project_name": "ShowB", "episode_name": "E02"},
    ]
    episodes = {
        ("ShowA", "E01"): _timed_rows(["Alpha one"]),
        ("ShowA", "E02"): _timed_rows(["Alpha two"]),
        ("ShowB", "E01"): _timed_rows(["Beta one"]),
        ("ShowB", "E02"): _timed_rows(["Beta two"]),
    }

    state_lock = threading.Lock()
    plan_active = {"cur": 0, "max": 0}
    write_active = {"cur": 0, "max": 0}
    load_counts = {"meta": [], "bible": [], "tm": [], "vocab": [], "freqs": [], "tm_adds": []}

    def fake_load_episode(p, e):
        with state_lock:
            plan_active["cur"] += 1
            plan_active["max"] = max(plan_active["max"], plan_active["cur"])
        try:
            # Make earlier items slower than later items to verify deterministic output ordering.
            time.sleep(0.05 if p == "ShowA" else 0.01)
            return {"data": [dict(r, translations=dict(r["translations"])) for r in episodes[(p, e)]]}
        finally:
            with state_lock:
                plan_active["cur"] -= 1

    def fake_load_proj_meta(project):
        time.sleep(0.02)
        with state_lock:
            load_counts["meta"].append(project)
        return {"target_language": "Greek", "glossary": {"terms": [{"source": "Hero", "target": "Ήρωας"}]}}

    def fake_compile_bible(project, proj_meta, model, target_language=None, explicit_cache=False):
        time.sleep(0.02)
        with state_lock:
            load_counts["bible"].append((project, target_language, model))
        return Bible(
            project_name=project,
            target_language=target_language or "Greek",
            system_instruction="SYS",
            fingerprint=f"fp-{project}",
            glossary=proj_meta.get("glossary", {"terms": []}),
            structured=False,
            model_name=model,
            glossary_in_system=False,
        )

    def fake_project_vocab(project):
        time.sleep(0.02)
        with state_lock:
            load_counts["vocab"].append(project)
        return {"hero"}

    class ThreadSafeSpyTM:
        def __init__(self, project, lang_code=None):
            time.sleep(0.02)
            self.project = project
            self.lang_code = lang_code
            with state_lock:
                load_counts["tm"].append((project, lang_code))

        def get_exact_matches(self, source_lines, **kwargs):
            return {}

        def build_few_shot_block(self, *a, **kw):
            return ""

        def add_translations(self, sources, targets, episode_name, characters=None):
            with state_lock:
                load_counts["tm_adds"].append((self.project, self.lang_code, list(sources)))
            return len(sources)

    def fake_save_episode(project, episode, rows, meta, **kw):
        with state_lock:
            write_active["cur"] += 1
            write_active["max"] = max(write_active["max"], write_active["cur"])
        try:
            time.sleep(0.04)
        finally:
            with state_lock:
                write_active["cur"] -= 1

    monkeypatch.setattr(bt_mod.storage, "load_episode", fake_load_episode)
    monkeypatch.setattr(bt_mod.storage, "load_project_metadata", fake_load_proj_meta)
    monkeypatch.setattr(bt_mod.storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(bt_mod.storage, "save_episode", fake_save_episode)
    monkeypatch.setattr(
        bt_mod.storage,
        "get_project_line_frequencies",
        lambda p: (load_counts["freqs"].append(p), {})[1],
    )
    monkeypatch.setattr(bt_mod, "compile_bible", fake_compile_bible)
    monkeypatch.setattr(gj_mod, "project_vocabulary", fake_project_vocab)
    monkeypatch.setattr(tm_mod, "TranslationMemory", ThreadSafeSpyTM)

    class FakeQueue:
        def __init__(self):
            self.updated = []
            self.repended = []

        def claim_backlog_window(self, n):
            return list(items)

        def repend(self, item_id):
            self.repended.append(item_id)

        def update_status(self, item_id, **kwargs):
            self.updated.append((item_id, kwargs))

    submitted_prompts = []

    class FakeBatches:
        def create(self, model, src):
            for req in src:
                submitted_prompts.append(req.contents[0].parts[0].text)
            return SimpleNamespace(name="batches/concurrent")

        def get(self, name):
            return SimpleNamespace(
                name=name,
                state="JOB_STATE_SUCCEEDED",
                dest=SimpleNamespace(
                    inlined_responses=[
                        SimpleNamespace(response=SimpleNamespace(text="1| Άλφα ένα")),
                        SimpleNamespace(response=SimpleNamespace(text="1| Άλφα δύο")),
                        SimpleNamespace(response=SimpleNamespace(text="1| Βήτα ένα")),
                        SimpleNamespace(response=SimpleNamespace(text="1| Βήτα δύο")),
                    ]
                ),
            )

    class FakeClient:
        def __init__(self):
            self.batches = FakeBatches()

    import google.genai as real_genai
    monkeypatch.setattr(real_genai, "Client", FakeClient)

    async def fast_sleep(_):
        return None

    bt = BatchTranslator()
    bt.queue = FakeQueue()
    monkeypatch.setattr(bt, "_over_budget", lambda cfg: False)
    monkeypatch.setattr("services.engine_policy.takes_queue", lambda engine, cfg: True)
    monkeypatch.setattr("services.batch_translator.asyncio.sleep", fast_sleep)

    applied = asyncio.run(
        bt.run_once({
            "batch_api_enabled": True,
            "queue_worker_paused": False,
            "tm_enabled": True,
            "default_translation_model": "gemini-2.5-flash",
            "batch_io_concurrency": 2,
        })
    )

    assert applied == 4
    assert bt.queue.repended == []
    # Bounded concurrency respected (never exceeded cap of 2, and actually ran concurrently).
    assert 2 == plan_active["max"]
    assert 2 == write_active["max"]
    # Request order strictly matches `items` order despite ShowA taking longer than ShowB.
    assert len(submitted_prompts) == 4
    assert "Alpha one" in submitted_prompts[0]
    assert "Alpha two" in submitted_prompts[1]
    assert "Beta one" in submitted_prompts[2]
    assert "Beta two" in submitted_prompts[3]
    # Queue completion updates applied in deterministic order.
    assert [item_id for item_id, _ in bt.queue.updated] == ["i1", "i2", "i3", "i4"]
    # _WindowContext caches loaded strictly once per key across concurrent threads.
    assert len(load_counts["meta"]) == 2 and set(load_counts["meta"]) == {"ShowA", "ShowB"}
    assert len(load_counts["bible"]) == 2
    assert len(load_counts["tm"]) == 2
    assert len(load_counts["vocab"]) == 2
    # Deferred TM writebacks flushed once per (project, target_code) group.
    assert load_counts["freqs"] == ["ShowA", "ShowB"]
    assert len(load_counts["tm_adds"]) == 2


def test_batch_with_a_cache_is_submitted_under_the_version_the_cache_belongs_to(monkeypatch):
    """A cache made for a -latest alias belongs to a concrete version; a request naming the alias is refused."""
    import asyncio
    from types import SimpleNamespace
    from utils import cache_manager

    sent = []

    class FakeBatches:
        def create(self, model, src):
            sent.append((model, src))
            if len(sent) == 1:
                raise RuntimeError("400 INVALID_ARGUMENT: CachedContent not found (or permission denied)")
            return SimpleNamespace(name="batches/bound")

        def get(self, name):
            return SimpleNamespace(name=name, state="JOB_STATE_SUCCEEDED", dest=SimpleNamespace(
                inlined_responses=[SimpleNamespace(response=SimpleNamespace(text="1| Γεια"))]))

    alias = "gemini-flash-lite-latest"
    bt = _make_poll_test_bt(monkeypatch, FakeBatches(), model=alias)

    async def resolve(items, config, ctx):
        ctx.project_meta["ShowA"] = {"target_language": "Greek"}
        ctx.caches[("ShowA", "el", alias)] = "cachedContents/bound"

    async def no_persist(*a, **k):
        return None

    monkeypatch.setattr(bt, "_resolve_window_caches", resolve)
    monkeypatch.setattr(cache_manager, "persist_cache_metadata_async", no_persist)
    cache_manager.register_cache_model("cachedContents/bound", "gemini-9.9-flash-lite")
    try:
        assert asyncio.run(bt.run_once({"batch_api_enabled": True})) == 1
    finally:
        cache_manager.clear_model_alias_cache()

    (cached_model, cached_src), (plain_model, plain_src) = sent
    assert cached_model == cached_src[0].model == "gemini-9.9-flash-lite"
    assert cached_src[0].config.cached_content == "cachedContents/bound"
    # The stale cache is dropped: the retry carries the whole instruction and goes to the alias again.
    assert plain_model == plain_src[0].model == alias
    assert plain_src[0].config.cached_content is None
    assert plain_src[0].config.system_instruction == "SYS"


def test_an_abandoned_batch_is_cancelled_before_its_episodes_are_queued_again(monkeypatch):
    """Google would otherwise finish and bill the batch while the same episodes are translated again."""
    import asyncio
    from types import SimpleNamespace

    cancelled = []

    class FakeBatches:
        def create(self, model, src):
            return SimpleNamespace(name="batches/slow")

        def get(self, name):
            return SimpleNamespace(name=name, state="JOB_STATE_RUNNING")

        def cancel(self, name):
            assert bt.queue.repended == []
            cancelled.append(name)

    bt = _make_poll_test_bt(monkeypatch, FakeBatches())
    assert asyncio.run(bt.run_once({"batch_api_enabled": True, "batch_max_wait_seconds": 60})) == 0
    assert cancelled == ["batches/slow"]
    assert bt.queue.repended == ["b1"]


def _two_language_episode(cues=5):
    """A real saved episode, and one plan per target language made in the same window."""
    from utils import storage

    storage.save_project_metadata("DuoShow", {
        "target_language": "Greek", "target_languages": ["Greek", "French"], "glossary": {"terms": []},
    })
    storage.save_episode("DuoShow", "E01", [
        {"id": str(i), "timecode": f"00:00:0{i},000 --> 00:00:0{i},900", "original": f"This is line number {i}",
         "translated": "", "translations": {}}
        for i in range(1, cues + 1)
    ], {})
    bt = BatchTranslator()
    greek, _ = bt._plan_item({"id": "g", "project_name": "DuoShow", "episode_name": "E01"}, {"tm_enabled": False})
    french, _ = bt._plan_item(
        {"id": "f", "project_name": "DuoShow", "episode_name": "E01", "lang": "fr",
         "options": '{"target_language_name": "French"}'}, {"tm_enabled": False})
    assert greek.is_primary and not french.is_primary
    for plan, text in ((greek, "Ελληνικά"), (french, "Français")):
        for i, row in enumerate(plan.rows, 1):
            row["translations"][plan.target_code] = f"{text} {i}"
            if plan.is_primary:
                row["translated"] = f"{text} {i}"
    return bt, greek, french


def _saved_rows():
    from utils import storage
    return storage.load_episode("DuoShow", "E01")["data"]


@pytest.mark.parametrize("order", ["greek_first", "french_first", "together"])
def test_two_languages_of_one_episode_in_one_window_are_both_saved(order):
    from concurrent.futures import ThreadPoolExecutor
    from utils import storage

    bt, greek, french = _two_language_episode()
    if order == "together":
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(bt._write_target, (greek, french)))
    else:
        for plan in (greek, french) if order == "greek_first" else (french, greek):
            bt._write_target(plan)

    for i, row in enumerate(_saved_rows(), 1):
        assert row["translations"] == {"el": f"Ελληνικά {i}", "fr": f"Français {i}"}
        assert row["translated"] == f"Ελληνικά {i}"
    assert storage.load_episode_metadata("DuoShow", "E01")["translated"] is True


def test_a_partial_save_keeps_the_other_language():
    bt, greek, french = _two_language_episode()
    bt._write_target(french)
    greek.rows[0]["translations"].pop("el")
    greek.rows[0]["translated"] = ""
    assert bt._save_partial_translations(greek)
    assert [r["translations"].get("el") for r in _saved_rows()][:2] == [None, "Ελληνικά 2"]
    assert all(r["translations"]["fr"] for r in _saved_rows())


def test_edits_made_while_the_batch_ran_are_kept():
    from utils import storage

    bt, greek, french = _two_language_episode()
    rows = _saved_rows()
    rows[0]["translations"]["de"] = "Deutsch 1"
    rows[1]["translations"]["el"] = rows[1]["translated"] = "Διορθωμένο"
    rows[2].update(timecode="00:00:03,100 --> 00:00:03,800", needs_review=True, review_issues="Check the name")
    storage.save_episode("DuoShow", "E01", rows)
    greek.rows[2].update(needs_review=True, review_issues="Wrong-script characters in translation")

    bt._write_target(greek)
    bt._write_target(french)

    rows = _saved_rows()
    assert rows[0]["translations"] == {"de": "Deutsch 1", "el": "Ελληνικά 1", "fr": "Français 1"}
    assert rows[1]["translated"] == rows[1]["translations"]["el"] == "Διορθωμένο"
    assert rows[2]["timecode"] == "00:00:03,100 --> 00:00:03,800"
    assert rows[2]["review_issues"] == "Check the name; Wrong-script characters in translation"


def test_cues_added_and_removed_while_the_batch_ran_do_not_shift_the_translation():
    from utils import storage

    bt, greek, _ = _two_language_episode(cues=9)
    rows = _saved_rows()
    new = {"id": "0", "timecode": "00:00:00,100 --> 00:00:00,900", "original": "A new first line",
           "translated": "", "translations": {}}
    storage.save_episode("DuoShow", "E01", [new] + rows[:3] + rows[4:])

    bt._write_target(greek)

    rows = _saved_rows()
    assert [r["translated"] for r in rows] == [""] + [f"Ελληνικά {i}" for i in (1, 2, 3, 5, 6, 7, 8, 9)]
    assert rows[0]["needs_review"] and "Translation missing" in rows[0]["review_issues"]


def test_an_episode_replaced_while_the_batch_ran_is_not_marked_translated():
    from utils import storage

    bt, greek, _ = _two_language_episode()
    rows = _saved_rows()
    for row in rows[1:]:
        row["original"] = "Other: " + row["original"]
    storage.save_episode("DuoShow", "E01", rows)

    with pytest.raises(RuntimeError, match="changed during the batch"):
        bt._write_target(greek)
    assert [r["translated"] for r in _saved_rows()] == ["Ελληνικά 1", "", "", "", ""]
    assert not storage.load_episode_metadata("DuoShow", "E01").get("translated")


def test_both_languages_keep_their_export_in_the_episode_metadata(monkeypatch):
    from utils import storage

    def fake_export(project, episode, rows, meta, lang_code=None, **kw):
        assert all(r["translations"].get(lang_code) for r in rows)
        meta.setdefault("arr_target_paths", {})[lang_code] = f"/m/E01.{lang_code}.srt"
        return f"/m/E01.{lang_code}.srt"

    monkeypatch.setattr("services.translation.export_formatter.auto_export_translated_subtitle", fake_export)
    bt, greek, french = _two_language_episode()
    meta = storage.load_episode_metadata("DuoShow", "E01") or {}
    storage.save_episode_metadata("DuoShow", "E01", {**meta, "arr_media_path": "/m/E01.mkv"})
    bt._write_target(greek)
    bt._write_target(french)
    meta = storage.load_episode_metadata("DuoShow", "E01")
    assert meta["arr_target_paths"] == {"el": "/m/E01.el.srt", "fr": "/m/E01.fr.srt"}
    assert meta["arr_targets"]["fr"]["target_path"] == "/m/E01.fr.srt"


def test_saving_several_episodes_of_a_project_at_once_does_not_deadlock(monkeypatch):
    """Without the episode index, the project statistics read episodes under the project lock."""
    import threading
    import time
    from utils import metadata_index, storage

    monkeypatch.setattr(metadata_index, "count_project_episodes", lambda project: None)
    storage.save_project_metadata("ManyShow", {"target_language": "Greek", "glossary": {"terms": []}})
    episodes = [f"E{i} [x]" for i in range(6)]
    for episode in episodes:
        storage.save_episode("ManyShow", episode, [
            {"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello there",
             "translated": "", "translations": {}}], {})
    bt = BatchTranslator()
    saved = []

    def save_repeatedly(episode):
        for _ in range(15):
            plan, _reqs = bt._plan_item(
                {"id": episode, "project_name": "ManyShow", "episode_name": episode}, {"tm_enabled": False})
            plan.rows[0]["translated"] = plan.rows[0]["translations"]["el"] = "Γεια"
            bt._write_target(plan)
            saved.append(episode)

    threads = [threading.Thread(target=save_repeatedly, args=(e,), daemon=True) for e in episodes]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + 45
    for thread in threads:
        thread.join(max(0, deadline - time.monotonic()))
    assert not any(thread.is_alive() for thread in threads)
    assert len(saved) == 15 * len(episodes)


def test_mixed_model_window_submits_and_polls_concurrently_near_max_latency(monkeypatch):
    """Mixed-model windows submit all remote jobs before waiting for the first to finish,
    complete near max(T_m) instead of sum(T_m), and aggregate completed plans deterministically."""
    import asyncio
    import threading
    import time
    from types import SimpleNamespace
    from services import batch_translator as bt_mod
    from utils.rate_limiter import RateLimiter

    models = ["gemini-2.5-pro", "gemini-2.5-flash", "gemini-flash-lite-latest"]
    limiters = {
        m: RateLimiter(requests_per_minute=60, daily_limit=1500, model_name=m, notify_concurrency=False)
        for m in models
    }
    monkeypatch.setattr("utils.rate_limiter.batch_per_model_rate_limiter.get_limiter", lambda m: limiters[m])

    items = [
        {"id": "m1", "project_name": "ShowA", "episode_name": "E01"},
        {"id": "m2", "project_name": "ShowB", "episode_name": "E01"},
        {"id": "m3", "project_name": "ShowC", "episode_name": "E01"},
    ]
    plans_by_id = {
        "m1": _ItemPlan(
            item=items[0],
            rows=_timed_rows(["Line from pro"]),
            target_code="el",
            is_primary=True,
            n_scenes=1,
            model="gemini-2.5-pro",
        ),
        "m2": _ItemPlan(
            item=items[1],
            rows=_timed_rows(["Line from flash"]),
            target_code="el",
            is_primary=True,
            n_scenes=1,
            model="gemini-2.5-flash",
        ),
        "m3": _ItemPlan(
            item=items[2],
            rows=_timed_rows(["Line from lite"]),
            target_code="el",
            is_primary=True,
            n_scenes=1,
            model="gemini-flash-lite-latest",
        ),
    }

    def fake_plan_item(it, cfg):
        p = plans_by_id[it["id"]]
        req = TranslationRequest(
            system_instruction="SYS",
            prompt=f"1| {p.rows[0]['original']}",
            response_schema=None,
            expected_count=1,
            structured=False,
            index_map=[0],
        )
        return p, [req]

    # Required polls per model at 0.04s/poll:
    # pro=4 (0.16s), flash=6 (0.24s), lite=2 (0.08s) -> sequential >= 0.48s, concurrent ~ 0.24s.
    polls_needed = {
        "batches/gemini-2.5-pro": 4,
        "batches/gemini-2.5-flash": 6,
        "batches/gemini-flash-lite-latest": 2,
    }
    replies = {
        "batches/gemini-2.5-pro": "1| Μετάφραση Pro",
        "batches/gemini-2.5-flash": "1| Μετάφραση Flash",
        "batches/gemini-flash-lite-latest": "1| Μετάφραση Lite",
    }
    poll_counts = {k: 0 for k in polls_needed}
    timeline = []
    state_lock = threading.Lock()
    all_submitted = threading.Event()
    submitted_count = {"n": 0}

    class FakeBatches:
        def create(self, model, src):
            with state_lock:
                timeline.append(("create", model))
                submitted_count["n"] += 1
                if submitted_count["n"] == len(models):
                    all_submitted.set()
            return SimpleNamespace(name=f"batches/{model}")

        def get(self, name):
            with state_lock:
                poll_counts[name] += 1
                count = poll_counts[name]
                if count >= polls_needed[name]:
                    timeline.append(("done", name))
                    return SimpleNamespace(
                        name=name,
                        state="JOB_STATE_SUCCEEDED",
                        dest=SimpleNamespace(
                            inlined_responses=[
                                SimpleNamespace(response=SimpleNamespace(text=replies[name]))
                            ]
                        ),
                    )
            return SimpleNamespace(name=name, state="JOB_STATE_RUNNING")

    class FakeClient:
        def __init__(self):
            self.batches = FakeBatches()

    class FakeQueue:
        def __init__(self):
            self.updated = []
            self.repended = []

        def claim_backlog_window(self, n):
            return list(items)

        def repend(self, item_id):
            self.repended.append(item_id)

        def update_status(self, item_id, **kwargs):
            self.updated.append((item_id, kwargs))

    flushed_orders = []

    def spy_flush(window_ctx):
        flushed_orders.append([p.item["id"] for p in window_ctx.completed_plans])

    real_sleep = asyncio.sleep

    async def short_poll_sleep(_seconds):
        await real_sleep(0.04)

    import google.genai as real_genai
    monkeypatch.setattr(real_genai, "Client", FakeClient)
    monkeypatch.setattr("services.engine_policy.takes_queue", lambda engine, cfg: True)
    monkeypatch.setattr(bt_mod.asyncio, "sleep", short_poll_sleep)

    bt = BatchTranslator()
    bt.queue = FakeQueue()
    monkeypatch.setattr(bt, "_over_budget", lambda cfg: False)
    monkeypatch.setattr(bt, "_plan_item", fake_plan_item)
    monkeypatch.setattr(bt, "_write_target", lambda p, s: 0)
    monkeypatch.setattr(bt, "_flush_window_writebacks", spy_flush)

    t0 = time.monotonic()
    applied = asyncio.run(
        bt.run_once({
            "batch_api_enabled": True,
            "queue_worker_paused": False,
            "context_cache_enabled": False,
            "batch_poll_seconds": 30,
        })
    )
    elapsed = time.monotonic() - t0

    assert applied == 3
    assert bt.queue.repended == []
    assert all_submitted.is_set()
    # All 3 remote batch jobs were submitted before the first job completed.
    assert [ev for ev, _ in timeline[:3]] == ["create", "create", "create"]
    assert set(m for _, m in timeline[:3]) == set(models)
    # Wall-clock time tracks max(T_m) (~0.24s), well below sequential sum(T_m) (~0.48s).
    assert elapsed < 0.42, f"Expected concurrent execution near max(T_m) (~0.24s), got {elapsed:.3f}s"
    # Translations landed on the exact right episodes.
    assert plans_by_id["m1"].rows[0]["translated"] == "Μετάφραση Pro"
    assert plans_by_id["m2"].rows[0]["translated"] == "Μετάφραση Flash"
    assert plans_by_id["m3"].rows[0]["translated"] == "Μετάφραση Lite"
    # Completed plans aggregated in deterministic model_groups order and flushed once at window end.
    assert flushed_orders == [["m1", "m2", "m3"]]


def test_resolve_window_caches_runs_concurrently_and_preserves_shared_project_slots(monkeypatch):
    """_resolve_window_caches loads unique project metadata and resolves cache groups concurrently
    within batch_io_concurrency without losing sibling cache slots on a shared project."""
    import asyncio
    import threading
    import time
    from services import batch_translator as bt_mod
    from services.batch_translator import _WindowContext
    from services.prompt_assembler import Bible
    from utils.cache_manager import _make_slot_key

    state_lock = threading.Lock()
    meta_active = {"cur": 0, "max": 0}
    cache_active = {"cur": 0, "max": 0}
    meta_loads = []

    def fake_load_project_metadata(project):
        with state_lock:
            meta_active["cur"] += 1
            meta_active["max"] = max(meta_active["max"], meta_active["cur"])
            meta_loads.append(project)
        try:
            time.sleep(0.05)
            return {
                "show_name": project,
                "target_language": "Greek",
                "glossary": {"terms": []},
                "context_guide": "Guide.",
            }
        finally:
            with state_lock:
                meta_active["cur"] -= 1

    def fake_compile_bible(project, proj_meta, model, target_language=None, explicit_cache=False):
        return Bible(
            project_name=project,
            target_language=target_language or "Greek",
            system_instruction="Long cacheable system instruction. " * 400,
            fingerprint=f"fp-{project}-{target_language}-{model}",
            glossary={"terms": []},
            structured=True,
            model_name=model,
        )

    real_sleep = asyncio.sleep

    async def fake_get_or_create_cache_async(meta, model_name, system_instruction, **kwargs):
        with state_lock:
            cache_active["cur"] += 1
            cache_active["max"] = max(cache_active["max"], cache_active["cur"])
        try:
            await real_sleep(0.06)
            target_lang = kwargs.get("target_language") or meta.get("target_language", "Greek")
            structured = kwargs.get("structured", True)
            slot_key = _make_slot_key(model_name, target_lang, structured)
            cache_name = f"cachedContents/{kwargs['project_name']}-{target_lang}-{model_name}"
            # Return ONLY this slot in context_cache_slots (simulating concurrent sibling snapshot).
            updated = {
                **meta,
                "context_cache_name": cache_name,
                "context_cache_slots": {
                    slot_key: {
                        "name": cache_name,
                        "fingerprint": f"fp-{slot_key}",
                        "expiry": "2099-01-01T00:00:00+00:00",
                    }
                },
            }
            return cache_name, updated
        finally:
            with state_lock:
                cache_active["cur"] -= 1

    monkeypatch.setattr(bt_mod.storage, "load_project_metadata", fake_load_project_metadata)
    monkeypatch.setattr(bt_mod, "compile_bible", fake_compile_bible)
    monkeypatch.setattr("utils.cache_manager.get_or_create_cache_async", fake_get_or_create_cache_async)

    items = [
        # Shared project with 2 sibling (target_code, model) cache slots:
        {"id": "s1", "project_name": "ShowShared", "episode_name": "E01", "options": '{"model": "gemini-2.5-flash"}'},
        {"id": "s2", "project_name": "ShowShared", "episode_name": "E02", "options": '{"model": "gemini-2.5-flash"}'},
        {
            "id": "s3",
            "project_name": "ShowShared",
            "episode_name": "E01",
            "lang": "fr",
            "options": '{"model": "gemini-2.5-pro", "target_language_name": "French"}',
        },
        {
            "id": "s4",
            "project_name": "ShowShared",
            "episode_name": "E02",
            "lang": "fr",
            "options": '{"model": "gemini-2.5-pro", "target_language_name": "French"}',
        },
        # Second project:
        {"id": "o1", "project_name": "ShowOther", "episode_name": "E01", "options": '{"model": "gemini-2.5-flash"}'},
        {"id": "o2", "project_name": "ShowOther", "episode_name": "E02", "options": '{"model": "gemini-2.5-flash"}'},
    ]

    bt = BatchTranslator()
    window_ctx = _WindowContext()
    cfg = {
        "context_cache_enabled": True,
        "batch_cache_min_items": 2,
        "batch_io_concurrency": 2,
        "default_translation_model": "gemini-2.5-flash",
    }

    asyncio.run(bt._resolve_window_caches(items, cfg, window_ctx))

    # Each unique project's metadata loaded once, concurrently up to batch_io_concurrency=2.
    assert sorted(meta_loads) == ["ShowOther", "ShowShared"]
    assert meta_active["max"] == 2
    # Cache creation ran concurrently and stayed bounded by batch_io_concurrency=2.
    assert cache_active["max"] == 2
    # All 3 cache groups resolved.
    assert window_ctx.caches[("ShowShared", "el", "gemini-2.5-flash")] == "cachedContents/ShowShared-Greek-gemini-2.5-flash"
    assert window_ctx.caches[("ShowShared", "fr", "gemini-2.5-pro")] == "cachedContents/ShowShared-French-gemini-2.5-pro"
    assert window_ctx.caches[("ShowOther", "el", "gemini-2.5-flash")] == "cachedContents/ShowOther-Greek-gemini-2.5-flash"
    # Shared project metadata retained BOTH sibling cache slots without overwriting either.
    shared_slots = window_ctx.project_meta["ShowShared"]["context_cache_slots"]
    slot_el_flash = _make_slot_key("gemini-2.5-flash", "Greek", True)
    slot_fr_pro = _make_slot_key("gemini-2.5-pro", "French", True)
    assert slot_el_flash in shared_slots
    assert slot_fr_pro in shared_slots
    assert shared_slots[slot_el_flash]["name"] == "cachedContents/ShowShared-Greek-gemini-2.5-flash"
    assert shared_slots[slot_fr_pro]["name"] == "cachedContents/ShowShared-French-gemini-2.5-pro"


def test_mixed_model_outcomes_isolate_failures_and_preserve_daily_limit_semantics(monkeypatch):
    """Concurrent model groups isolate DailyLimitExhausted, stale-cache retries, and poll errors;
    DailyLimitExhausted is raised only when zero groups submit and at least one hit a daily limit."""
    import asyncio
    from types import SimpleNamespace
    from services import batch_translator as bt_mod
    from utils import cache_manager
    from utils.rate_limiter import DailyLimitExhausted, RateLimiter

    # --- Case A: 1 daily-exhausted, 1 stale-cache-retry->success, 1 non-retryable poll error ---
    pro_limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name="gemini-2.5-pro", notify_concurrency=False)
    pro_limiter.trigger_daily_limit()
    flash_limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name="gemini-2.5-flash", notify_concurrency=False)
    lite_limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name="gemini-flash-lite-latest", notify_concurrency=False)
    limiters = {
        "gemini-2.5-pro": pro_limiter,
        "gemini-2.5-flash": flash_limiter,
        "gemini-flash-lite-latest": lite_limiter,
    }
    monkeypatch.setattr("utils.rate_limiter.batch_per_model_rate_limiter.get_limiter", lambda m: limiters[m])

    items_a = [
        {"id": "p1", "project_name": "ShowPro", "episode_name": "E01", "attempts": 1},
        {"id": "f1", "project_name": "ShowFlash", "episode_name": "E01", "attempts": 1},
        {"id": "l1", "project_name": "ShowLite", "episode_name": "E01", "attempts": 1},
    ]
    plans_a = {
        "p1": _ItemPlan(item=items_a[0], rows=_timed_rows(["Pro line"]), target_code="el", is_primary=True, n_scenes=1, model="gemini-2.5-pro"),
        "f1": _ItemPlan(item=items_a[1], rows=_timed_rows(["Flash line"]), target_code="el", is_primary=True, n_scenes=1, model="gemini-2.5-flash"),
        "l1": _ItemPlan(item=items_a[2], rows=_timed_rows(["Lite line"]), target_code="el", is_primary=True, n_scenes=1, model="gemini-flash-lite-latest"),
    }

    def fake_plan_a(it, cfg):
        p = plans_a[it["id"]]
        req = TranslationRequest(
            system_instruction="SYS",
            prompt=f"1| {p.rows[0]['original']}",
            response_schema=None,
            expected_count=1,
            structured=False,
            index_map=[0],
        )
        return p, [req]

    flash_attempts = {"n": 0}

    class FakeBatchesA:
        def create(self, model, src):
            if model == "gemini-2.5-flash":
                flash_attempts["n"] += 1
                if flash_attempts["n"] == 1:
                    raise RuntimeError("404 NOT_FOUND: CachedContent cachedContents/stale-flash not found")
            return SimpleNamespace(name=f"batches/{model}")

        def get(self, name):
            if name == "batches/gemini-flash-lite-latest":
                raise RuntimeError("404 NOT_FOUND: batch job missing")
            return SimpleNamespace(
                name=name,
                state="JOB_STATE_SUCCEEDED",
                dest=SimpleNamespace(
                    inlined_responses=[SimpleNamespace(response=SimpleNamespace(text="1| Γεια Flash"))]
                ),
            )

    class FakeClientA:
        def __init__(self):
            self.batches = FakeBatchesA()

    class FakeQueue:
        def __init__(self, claimed):
            self.claimed = claimed
            self.updated = []
            self.repended = []

        def claim_backlog_window(self, n):
            return list(self.claimed)

        def repend(self, item_id):
            self.repended.append(item_id)

        def update_status(self, item_id, **kwargs):
            self.updated.append((item_id, kwargs))

    async def fast_sleep(_):
        return None

    async def resolve_with_flash_cache(items, config, ctx):
        ctx.project_meta["ShowFlash"] = {"target_language": "Greek"}
        ctx.caches[("ShowFlash", "el", "gemini-2.5-flash")] = "cachedContents/stale-flash"

    async def no_persist(*a, **k):
        return None

    flushed_a = []
    import google.genai as real_genai
    monkeypatch.setattr(real_genai, "Client", FakeClientA)
    monkeypatch.setattr("services.engine_policy.takes_queue", lambda engine, cfg: True)
    monkeypatch.setattr(bt_mod.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(cache_manager, "persist_cache_metadata_async", no_persist)

    bt = BatchTranslator()
    bt.queue = FakeQueue(items_a)
    monkeypatch.setattr(bt, "_over_budget", lambda cfg: False)
    monkeypatch.setattr(bt, "_resolve_window_caches", resolve_with_flash_cache)
    monkeypatch.setattr(bt, "_plan_item", fake_plan_a)
    monkeypatch.setattr(bt, "_write_target", lambda p, s: 0)
    monkeypatch.setattr(bt, "_flush_window_writebacks", lambda ctx: flushed_a.append([p.item["id"] for p in ctx.completed_plans]))

    applied = asyncio.run(bt.run_once({"batch_api_enabled": True, "queue_worker_paused": False}))
    assert applied == 1
    assert flash_attempts["n"] == 2
    assert bt.queue.repended == ["l1"]
    updates_a = dict(bt.queue.updated)
    assert updates_a["p1"]["status"] == "pending"
    assert updates_a["p1"]["next_retry_at"] is not None
    assert updates_a["p1"]["attempts"] == 0
    assert updates_a["f1"]["status"] == "completed"
    assert flushed_a == [["f1"]]

    # --- Case B: Zero groups submit (1 DailyLimitExhausted + 1 submit error) -> raises DailyLimitExhausted ---
    items_b = [
        {"id": "p2", "project_name": "ShowPro", "episode_name": "E02", "attempts": 2},
        {"id": "f2", "project_name": "ShowFlash", "episode_name": "E02", "attempts": 1},
    ]
    plans_b = {
        "p2": _ItemPlan(item=items_b[0], rows=_timed_rows(["Pro line 2"]), target_code="el", is_primary=True, n_scenes=1, model="gemini-2.5-pro"),
        "f2": _ItemPlan(item=items_b[1], rows=_timed_rows(["Flash line 2"]), target_code="el", is_primary=True, n_scenes=1, model="gemini-2.5-flash"),
    }

    def fake_plan_b(it, cfg):
        p = plans_b[it["id"]]
        req = TranslationRequest(
            system_instruction="SYS",
            prompt=f"1| {p.rows[0]['original']}",
            response_schema=None,
            expected_count=1,
            structured=False,
            index_map=[0],
        )
        return p, [req]

    class FakeBatchesB:
        def create(self, model, src):
            raise RuntimeError("400 FAILED_PRECONDITION: Precondition check failed.")

        def get(self, name):
            raise AssertionError("batches.get must not be called when submit fails")

    class FakeClientB:
        def __init__(self):
            self.batches = FakeBatchesB()

    monkeypatch.setattr(real_genai, "Client", FakeClientB)
    bt_b = BatchTranslator()
    bt_b.queue = FakeQueue(items_b)
    monkeypatch.setattr(bt_b, "_over_budget", lambda cfg: False)
    monkeypatch.setattr(bt_b, "_plan_item", fake_plan_b)

    with pytest.raises(DailyLimitExhausted):
        asyncio.run(bt_b.run_once({"batch_api_enabled": True, "queue_worker_paused": False, "context_cache_enabled": False}))

    assert bt_b.queue.repended == ["f2"]
    updates_b = dict(bt_b.queue.updated)
    assert updates_b["p2"]["status"] == "pending"
    assert updates_b["p2"]["next_retry_at"] is not None
    assert updates_b["p2"]["attempts"] == 1


def test_concurrent_model_groups_share_batch_io_concurrency_cap_during_finalization(monkeypatch):
    """Concurrent model groups share a single finalize_sem bounded by batch_io_concurrency."""
    import asyncio
    import threading
    import time
    from types import SimpleNamespace
    from services import batch_translator as bt_mod
    from utils.rate_limiter import RateLimiter

    models = ["gemini-2.5-pro", "gemini-2.5-flash"]
    limiters = {
        m: RateLimiter(requests_per_minute=60, daily_limit=1500, model_name=m, notify_concurrency=False)
        for m in models
    }
    monkeypatch.setattr("utils.rate_limiter.batch_per_model_rate_limiter.get_limiter", lambda m: limiters[m])

    items = [
        {"id": "p1", "project_name": "ShowA", "episode_name": "E01"},
        {"id": "p2", "project_name": "ShowA", "episode_name": "E02"},
        {"id": "f1", "project_name": "ShowB", "episode_name": "E01"},
        {"id": "f2", "project_name": "ShowB", "episode_name": "E02"},
    ]
    plans = {
        "p1": _ItemPlan(item=items[0], rows=_timed_rows(["A1"]), target_code="el", is_primary=True, n_scenes=1, model="gemini-2.5-pro"),
        "p2": _ItemPlan(item=items[1], rows=_timed_rows(["A2"]), target_code="el", is_primary=True, n_scenes=1, model="gemini-2.5-pro"),
        "f1": _ItemPlan(item=items[2], rows=_timed_rows(["B1"]), target_code="el", is_primary=True, n_scenes=1, model="gemini-2.5-flash"),
        "f2": _ItemPlan(item=items[3], rows=_timed_rows(["B2"]), target_code="el", is_primary=True, n_scenes=1, model="gemini-2.5-flash"),
    }

    def fake_plan_item(it, cfg):
        p = plans[it["id"]]
        req = TranslationRequest(
            system_instruction="SYS",
            prompt=f"1| {p.rows[0]['original']}",
            response_schema=None,
            expected_count=1,
            structured=False,
            index_map=[0],
        )
        return p, [req]

    write_lock = threading.Lock()
    write_active = {"cur": 0, "max": 0}

    def slow_write_target(plan, stats):
        with write_lock:
            write_active["cur"] += 1
            write_active["max"] = max(write_active["max"], write_active["cur"])
        try:
            time.sleep(0.05)
            return 0
        finally:
            with write_lock:
                write_active["cur"] -= 1

    class FakeBatches:
        def create(self, model, src):
            return SimpleNamespace(name=f"batches/{model}")

        def get(self, name):
            return SimpleNamespace(
                name=name,
                state="JOB_STATE_SUCCEEDED",
                dest=SimpleNamespace(
                    inlined_responses=[
                        SimpleNamespace(response=SimpleNamespace(text="1| Ένα")),
                        SimpleNamespace(response=SimpleNamespace(text="1| Δύο")),
                    ]
                ),
            )

    class FakeClient:
        def __init__(self):
            self.batches = FakeBatches()

    class FakeQueue:
        def __init__(self):
            self.updated = []
            self.repended = []

        def claim_backlog_window(self, n):
            return list(items)

        def repend(self, item_id):
            self.repended.append(item_id)

        def update_status(self, item_id, **kwargs):
            self.updated.append((item_id, kwargs))

    async def fast_sleep(_):
        return None

    import google.genai as real_genai
    monkeypatch.setattr(real_genai, "Client", FakeClient)
    monkeypatch.setattr("services.engine_policy.takes_queue", lambda engine, cfg: True)
    monkeypatch.setattr(bt_mod.asyncio, "sleep", fast_sleep)

    bt = BatchTranslator()
    bt.queue = FakeQueue()
    monkeypatch.setattr(bt, "_over_budget", lambda cfg: False)
    monkeypatch.setattr(bt, "_plan_item", fake_plan_item)
    monkeypatch.setattr(bt, "_write_target", slow_write_target)

    applied = asyncio.run(
        bt.run_once({
            "batch_api_enabled": True,
            "queue_worker_paused": False,
            "context_cache_enabled": False,
            "batch_io_concurrency": 2,
        })
    )

    assert applied == 4
    assert bt.queue.repended == []
    assert write_active["max"] == 2

