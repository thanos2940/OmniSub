"""Project-wide wrong-alphabet repair: batching, verification and persistence.

The load-bearing property here is request economy — every ticketed line in a whole
project rides a *shared* batched call, never one call per line or per episode.
"""

import pytest
from unittest.mock import patch

from utils import storage
from utils.jobs_manager import jobs
from services import script_repair_service as srs


@pytest.fixture(autouse=True)
def model_engine():
    """These tests drive the Gemini model path (the default engine is the agent CLI: test_agy_first.py)."""
    storage.save_global_config({"translation_engine": "model"})


@pytest.fixture
def project(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)

    from utils import metadata_index
    monkeypatch.setattr(metadata_index, "DB_FILE", tmp_path / "omnisub_test.db")
    metadata_index._init()

    name = "Test Show"
    storage.create_project(name, {"show_name": name, "target_language": "Greek"})
    return name


def _rows(pairs):
    return [{"original": o, "translated": t, "translations": {"el": t}} for o, t in pairs]


def _seed(project, episodes):
    for ep_name, pairs in episodes.items():
        storage.save_episode(project, ep_name, _rows(pairs), {"translated": True})


class _Recorder:
    """Stands in for the model: records prompts, echoes back clean Greek."""

    def __init__(self, reply=None):
        self.prompts = []
        self.reply = reply

    async def __call__(self, model_name, prompt, **kwargs):
        self.prompts.append(prompt)
        if self.reply is not None:
            return self.reply
        # One corrected line per numbered item in the prompt.
        n = sum(1 for line in prompt.splitlines() if line and line[0].isdigit() and "| EN:" in line)
        return "\n".join(f"{i}| Διορθωμένη γραμμή {i}" for i in range(1, n + 1))


@pytest.mark.asyncio
async def test_whole_project_is_repaired_in_one_batched_request(project, monkeypatch):
    """20 bad lines spread over 4 episodes must cost ONE call, not 4 and not 20."""
    _seed(project, {
        f"S01E0{e}": [(f"Major {i}!", "Ταγματάρχה!") for i in range(5)]
        for e in range(1, 5)
    })

    recorder = _Recorder()
    with patch("adk_agents.llm_factory.generate", recorder):
        from utils.jobs_manager import create_job
        job_id = create_job("script_repair", project_name=project)
        await srs.repair_project_scripts(job_id, project, model="fake-model", export=False)

    assert len(recorder.prompts) == 1
    result = jobs[job_id].result
    assert result["lines_repaired"] == 20
    assert result["requests"] == 1
    assert result["lines_flagged"] == 0

    # The one prompt carried every line, numbered.
    assert "20| EN:" in recorder.prompts[0]


@pytest.mark.asyncio
async def test_chunking_splits_large_projects_but_stays_batched(project):
    _seed(project, {"S01E01": [(f"Major {i}!", "Ταγματάρχה!") for i in range(25)]})

    recorder = _Recorder()
    with patch("adk_agents.llm_factory.generate", recorder):
        from utils.jobs_manager import create_job
        job_id = create_job("script_repair", project_name=project)
        await srs.repair_project_scripts(job_id, project, model="fake-model",
                                         chunk_size=10, export=False)

    assert len(recorder.prompts) == 3          # 10 + 10 + 5, not 25
    assert jobs[job_id].result["lines_repaired"] == 25


@pytest.mark.asyncio
async def test_deterministic_fixes_cost_no_request(project):
    """Look-alike characters are repaired without ever calling the model."""
    _seed(project, {"S01E01": [("I don't know.", "Δεv ξέρω."), ("Yes.", "Ναι.")]})

    recorder = _Recorder()
    with patch("adk_agents.llm_factory.generate", recorder):
        from utils.jobs_manager import create_job
        job_id = create_job("script_repair", project_name=project)
        await srs.repair_project_scripts(job_id, project, model="fake-model", export=False)

    assert recorder.prompts == []
    assert jobs[job_id].result["chars_fixed"] == 1
    assert storage.load_episode(project, "S01E01")["data"][0]["translated"] == "Δεν ξέρω."


@pytest.mark.asyncio
async def test_use_llm_false_flags_instead_of_calling(project):
    _seed(project, {"S01E01": [("Major!", "Ταγματάρχה!")]})

    recorder = _Recorder()
    with patch("adk_agents.llm_factory.generate", recorder):
        from utils.jobs_manager import create_job
        job_id = create_job("script_repair", project_name=project)
        await srs.repair_project_scripts(job_id, project, use_llm=False, export=False)

    assert recorder.prompts == []
    result = jobs[job_id].result
    assert result["lines_repaired"] == 0
    assert result["lines_flagged"] == 1
    row = storage.load_episode(project, "S01E01")["data"][0]
    assert row["needs_review"] is True
    assert "Wrong-script" in row["review_issues"]


@pytest.mark.asyncio
async def test_a_still_contaminated_reply_is_rejected_and_flagged(project):
    _seed(project, {"S01E01": [("Major!", "Ταγματάρχה!")]})

    recorder = _Recorder(reply="1| Ταγματάρχה!")     # same contamination back
    with patch("adk_agents.llm_factory.generate", recorder):
        from utils.jobs_manager import create_job
        job_id = create_job("script_repair", project_name=project)
        await srs.repair_project_scripts(job_id, project, model="fake-model", export=False)

    result = jobs[job_id].result
    assert result["lines_repaired"] == 0
    assert result["lines_flagged"] == 1
    row = storage.load_episode(project, "S01E01")["data"][0]
    assert row["needs_review"] is True


@pytest.mark.asyncio
async def test_repairs_are_written_back_to_the_right_episode_and_line(project):
    """Item numbers are project-wide, so mis-routing across episodes is the risk."""
    _seed(project, {
        "S01E01": [("Fine.", "Εντάξει."), ("Major!", "Ταγματάρχה!")],
        "S01E02": [("Hello.", "Γεια."), ("Colonel!", "Συνταγματάρχה!")],
    })

    async def fake_generate(model_name, prompt, **kwargs):
        return "1| Ταγματάρχη!\n2| Συνταγματάρχη!"

    with patch("adk_agents.llm_factory.generate", fake_generate):
        from utils.jobs_manager import create_job
        job_id = create_job("script_repair", project_name=project)
        await srs.repair_project_scripts(job_id, project, model="fake-model", export=False)

    ep1 = storage.load_episode(project, "S01E01")["data"]
    ep2 = storage.load_episode(project, "S01E02")["data"]
    assert ep1[0]["translated"] == "Εντάξει."          # clean line untouched
    assert ep1[1]["translated"] == "Ταγματάρχη!"
    assert ep2[0]["translated"] == "Γεια."
    assert ep2[1]["translated"] == "Συνταγματάρχη!"


@pytest.mark.asyncio
async def test_clean_project_completes_without_touching_anything(project):
    _seed(project, {"S01E01": [("Yes.", "Ναι."), ("No.", "Όχι.")]})

    recorder = _Recorder()
    with patch("adk_agents.llm_factory.generate", recorder):
        from utils.jobs_manager import create_job
        job_id = create_job("script_repair", project_name=project)
        await srs.repair_project_scripts(job_id, project, export=False)

    assert recorder.prompts == []
    assert jobs[job_id].status == "completed"
    assert jobs[job_id].result["episodes_changed"] == 0


@pytest.mark.asyncio
async def test_rejects_untranslated_english_regression_without_overwriting(project):
    rows = [
        {
            "original": "Major are you there?",
            "translated": "Ταγματάρχה είσαι εκεί;",
            "translations": {"el": "Ταγματάρχה είσαι εκεί;"},
            "needs_review": True,
            "review_issues": "Conformance: CPS 25 > 20",
        }
    ]
    storage.save_episode(project, "S01E01", rows, {"translated": True})

    recorder = _Recorder(reply="1| Major are you there?")
    with patch("adk_agents.llm_factory.generate", recorder):
        from utils.jobs_manager import create_job
        job_id = create_job("script_repair", project_name=project)
        await srs.repair_project_scripts(job_id, project, model="fake-model", export=False)

    result = jobs[job_id].result
    assert result["lines_repaired"] == 0
    assert result["lines_flagged"] == 1
    saved = storage.load_episode(project, "S01E01")["data"][0]
    assert saved["translated"] == "Ταγματάρχה είσαι εκεί;"
    assert saved["needs_review"] is True
    assert "Conformance: CPS 25 > 20" in saved["review_issues"]
    assert "Wrong-script" in saved["review_issues"]


@pytest.mark.asyncio
async def test_rejects_dropped_inline_tags_regression_without_overwriting(project):
    _seed(project, {
        "S01E01": [
            ("<i>Major!</i>", "<i>Ταγματάρχה!</i>"),
            (r"{\an8}Watch out!", r"{\an8}Πρόσεχεה!"),
        ]
    })

    recorder = _Recorder(reply="1| Ταγματάρχη!\n2| Πρόσεχε!")
    with patch("adk_agents.llm_factory.generate", recorder):
        from utils.jobs_manager import create_job
        job_id = create_job("script_repair", project_name=project)
        await srs.repair_project_scripts(job_id, project, model="fake-model", export=False)

    result = jobs[job_id].result
    assert result["lines_repaired"] == 0
    assert result["lines_flagged"] == 2
    ep = storage.load_episode(project, "S01E01")["data"]
    assert ep[0]["translated"] == "<i>Ταγματάρχה!</i>"
    assert ep[1]["translated"] == r"{\an8}Πρόσεχεה!"
    assert ep[0]["needs_review"] is True
    assert ep[1]["needs_review"] is True


@pytest.mark.asyncio
async def test_rejects_truncated_greek_regression_without_overwriting(project):
    long_src = (
        "Even if my Archer-class ability to sustain my life reaches its limits, "
        "given the vast difference in our fighting abilities, it won't even prove "
        "to be a handicap."
    )
    orig_trans = (
        "Ακόμη κι αν η ικανότητα του Τοξότηה να με συντηρεί φτάσει στα όριά της, "
        "δεδομένης της τεράστιας διαφοράς στις ικανότητές μας στη μάχη, δεν θα "
        "αποδειχθεί καν μειονέκτημα."
    )
    _seed(project, {"S01E01": [(long_src, orig_trans)]})

    truncated_reply = "1| Ακόμη κι αν η ικανότητα του Τοξότη να με συντηρεί φτάσει στα όριά της,"
    recorder = _Recorder(reply=truncated_reply)
    with patch("adk_agents.llm_factory.generate", recorder):
        from utils.jobs_manager import create_job
        job_id = create_job("script_repair", project_name=project)
        await srs.repair_project_scripts(job_id, project, model="fake-model", export=False)

    result = jobs[job_id].result
    assert result["lines_repaired"] == 0
    assert result["lines_flagged"] == 1
    saved = storage.load_episode(project, "S01E01")["data"][0]
    assert saved["translated"] == orig_trans
    assert saved["needs_review"] is True


@pytest.mark.asyncio
async def test_verified_repair_selectively_clears_flags_and_normalizes_greek_question_mark(project):
    rows = [
        {
            "original": "Major!",
            "translated": "Ταγματάρχה!",
            "translations": {"el": "Ταγματάρχה!"},
            "needs_review": True,
            "review_issues": "Conformance: line too long (45>42); too many lines (3>2) | Wrong-script characters in translation",
        },
        {
            "original": "Colonel!",
            "translated": "Συνταγματάρχה!",
            "translations": {"el": "Συνταγματάρχה!"},
            "needs_review": True,
            "review_issues": "Reproduced a blacklisted translation; Wrong-script characters in translation",
        },
        {
            "original": "Can you hear me?",
            "translated": "Με ακούsheτε;",
            "translations": {"el": "Με ακούsheτε;"},
            "needs_review": True,
            "review_issues": "Wrong-script characters in translation",
        },
    ]
    storage.save_episode(project, "S01E01", rows, {"translated": True})

    recorder = _Recorder(reply="1| Ταγματάρχη!\n2| Συνταγματάρχη!\n3| Με ακούτε?")
    with patch("adk_agents.llm_factory.generate", recorder):
        from utils.jobs_manager import create_job
        job_id = create_job("script_repair", project_name=project)
        await srs.repair_project_scripts(job_id, project, model="fake-model", export=False)

    result = jobs[job_id].result
    assert result["lines_repaired"] == 3
    assert result["lines_flagged"] == 0

    ep = storage.load_episode(project, "S01E01")["data"]
    assert ep[0]["translated"] == "Ταγματάρχη!"
    assert ep[0]["needs_review"] is True
    assert ep[0]["review_issues"] == "Conformance: line too long (45>42); too many lines (3>2)"

    assert ep[1]["translated"] == "Συνταγματάρχη!"
    assert ep[1]["needs_review"] is True
    assert ep[1]["review_issues"] == "Reproduced a blacklisted translation"

    assert ep[2]["translated"] == "Με ακούτε;"
    assert "needs_review" not in ep[2]
    assert "review_issues" not in ep[2]


@pytest.mark.asyncio
async def test_repair_chunk_calls_generate_directly_without_outer_rate_limited_call(monkeypatch):
    """_repair_chunk() must delegate directly to generate() without an outer rate_limited_call."""
    captured = {}

    async def fake_generate(**kwargs):
        captured.update(kwargs)
        return "1| Ταγματάρχη!"

    rate_limit_called = False

    async def fake_rate_limited_call(func, *args, **kwargs):
        nonlocal rate_limit_called
        rate_limit_called = True
        return await func()

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)
    monkeypatch.setattr("utils.api_call_wrapper.rate_limited_call", fake_rate_limited_call)

    chunk = [{
        "source": "Major!",
        "current": "Ταγματάρχה!",
        "issues": ["Wrong-script characters in translation"],
    }]
    result = await srs._repair_chunk(chunk, "Greek", "gemini-2.5-flash")

    assert rate_limit_called is False
    assert result == {1: "Ταγματάρχη!"}
    assert captured["model_name"] == "gemini-2.5-flash"
    assert captured["system_instruction"] == "You are a meticulous Greek subtitle corrector."
    assert captured["role"] == "repair"
    assert "1| EN: Major!" in captured["prompt"]


@pytest.mark.asyncio
async def test_repair_chunk_debits_single_token_through_generate_cached(monkeypatch):
    """One successful _repair_chunk() call debits exactly 1 token on the per-model limiter."""
    from types import SimpleNamespace
    from utils.rate_limiter import RateLimiter, per_model_rate_limiter

    limiter = RateLimiter(requests_per_minute=60, daily_limit=100, model_name="gemini-2.5-flash")
    orig_acquire = limiter.acquire
    acquire_count = 0

    async def counting_acquire():
        nonlocal acquire_count
        acquire_count += 1
        return await orig_acquire()

    monkeypatch.setattr(limiter, "acquire", counting_acquire)
    monkeypatch.setattr(per_model_rate_limiter, "get_limiter", lambda _model: limiter)

    api_calls = 0

    def fake_generate_content(**_kwargs):
        nonlocal api_calls
        api_calls += 1
        return SimpleNamespace(text="1| Ταγματάρχη!", model_version="gemini-2.5-flash", usage_metadata=None)

    fake_client = SimpleNamespace(models=SimpleNamespace(generate_content=fake_generate_content))
    monkeypatch.setattr("services.cached_translator._get_client", lambda _api_key=None: fake_client)

    chunk = [{
        "source": "Major!",
        "current": "Ταγματάρχה!",
        "issues": ["Wrong-script characters in translation"],
    }]
    result = await srs._repair_chunk(chunk, "Greek", "gemini-2.5-flash")

    assert result == {1: "Ταγματάρχη!"}
    assert api_calls == 1
    assert acquire_count == 1
    assert limiter._daily_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: __import__("google.api_core.exceptions", fromlist=["ServiceUnavailable"]).ServiceUnavailable("503 unavailable"),
        lambda: __import__("google.api_core.exceptions", fromlist=["DeadlineExceeded"]).DeadlineExceeded("504 timeout"),
    ],
    ids=["503_service_unavailable", "504_deadline_exceeded"],
)
async def test_repair_chunk_transient_errors_trigger_at_most_four_attempts(monkeypatch, exc_factory):
    """Single-layer retries must cap 503/timeout failures at 4 attempts and 4 token debits."""
    from types import SimpleNamespace
    from utils.rate_limiter import RateLimiter, per_model_rate_limiter

    limiter = RateLimiter(requests_per_minute=60, daily_limit=100, model_name="gemini-2.5-flash")
    orig_acquire = limiter.acquire
    acquire_count = 0

    async def counting_acquire():
        nonlocal acquire_count
        acquire_count += 1
        return await orig_acquire()

    monkeypatch.setattr(limiter, "acquire", counting_acquire)
    monkeypatch.setattr(per_model_rate_limiter, "get_limiter", lambda _model: limiter)

    async def noop_sleep(_delay):
        return None

    monkeypatch.setattr("utils.api_call_wrapper.asyncio.sleep", noop_sleep)

    exc = exc_factory()
    api_calls = 0

    def failing_generate_content(**_kwargs):
        nonlocal api_calls
        api_calls += 1
        raise exc

    fake_client = SimpleNamespace(models=SimpleNamespace(generate_content=failing_generate_content))
    monkeypatch.setattr("services.cached_translator._get_client", lambda _api_key=None: fake_client)

    chunk = [{
        "source": "Major!",
        "current": "Ταγματάρχה!",
        "issues": ["Wrong-script characters in translation"],
    }]
    with pytest.raises(type(exc)):
        await srs._repair_chunk(chunk, "Greek", "gemini-2.5-flash")

    assert api_calls == 4
    assert acquire_count == 4
    assert limiter._daily_count == 4


@pytest.mark.asyncio
async def test_daily_limit_exhausted_stops_repair_loop_and_flags_remaining_lines(project):
    """DailyLimitExhausted from generate() must halt remaining chunks and flag unfinished lines."""
    from utils.rate_limiter import DailyLimitExhausted

    _seed(project, {
        "S01E01": [(f"Major {i}!", "Ταγματάρχה!") for i in range(6)],
    })

    calls = 0

    async def fake_generate(model_name, prompt, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return "1| Ταγματάρχη 0!\n2| Ταγματάρχη 1!"
        raise DailyLimitExhausted(100, 100)

    with patch("adk_agents.llm_factory.generate", fake_generate):
        from utils.jobs_manager import create_job
        job_id = create_job("script_repair", project_name=project)
        await srs.repair_project_scripts(job_id, project, model="fake-model", chunk_size=2, export=False)

    assert calls == 2  # Chunk 1 succeeded, chunk 2 hit DailyLimitExhausted, chunk 3 never attempted.
    result = jobs[job_id].result
    assert jobs[job_id].status == "completed"
    assert result["requests"] == 1
    assert result["lines_repaired"] == 2
    assert result["lines_flagged"] == 4

    ep = storage.load_episode(project, "S01E01")["data"]
    assert ep[0]["translated"] == "Ταγματάρχη 0!"
    assert ep[1]["translated"] == "Ταγματάρχη 1!"
    for idx in range(2, 6):
        assert ep[idx]["translated"] == "Ταγματάρχה!"
        assert ep[idx]["needs_review"] is True
        assert "Wrong-script" in ep[idx]["review_issues"]


@pytest.mark.asyncio
@pytest.mark.parametrize("use_agent_mode", [False, True], ids=["standard_llm", "agent_mode"])
async def test_repair_chunk_forwards_sanitization_context_in_both_modes(monkeypatch, use_agent_mode):
    from utils.llm_utils import parse_translations_from_text as real_parse

    chunk = [
        {"source": "How are you?", "current": "Ταγματάρχה", "issues": ["Wrong-script"]},
        {"source": "He - No!", "current": "Ελ - Όχιה!", "issues": ["Wrong-script"]},
    ]
    reply = (
        "```text\n"
        "1| How are you? -> ¿Cómo estás?\n"
        "2| El - ¡No!\n"
        "```\n"
        "Done."
    )

    monkeypatch.setattr("services.agy_llm.agent_mode", lambda: use_agent_mode)
    if use_agent_mode:
        async def fake_acomplete(prompt, **kwargs):
            return reply
        monkeypatch.setattr("services.agy_llm.acomplete", fake_acomplete)
    else:
        async def fake_generate(**kwargs):
            return reply
        monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    captured_calls = []

    def spy_parse(*args, **kwargs):
        captured_calls.append(kwargs)
        return real_parse(*args, **kwargs)

    monkeypatch.setattr("utils.llm_utils.parse_translations_from_text", spy_parse)

    result = await srs._repair_chunk(chunk, "Spanish", "gemini-2.5-flash", target_lang_code="es")

    assert len(captured_calls) == 1
    assert captured_calls[0]["source_lines"] == ["How are you?", "He - No!"]
    assert captured_calls[0]["target_lang"] == "Spanish"
    assert captured_calls[0]["target_lang_code"] == "es"
    assert result == {
        1: "¿Cómo estás?",
        2: "El - ¡No!",
    }


@pytest.mark.asyncio
async def test_repair_project_scripts_passes_target_lang_code_and_handles_fenced_multiline_reply(project):
    _seed(project, {
        "S01E01": [
            ("- Major!\n- Wait!", "- Ταγματάρχה!\n- Περίμενε!"),
            ("Colonel!", "Συνταγματάρχה!"),
        ]
    })

    captured_lang_codes = []
    real_repair_chunk = srs._repair_chunk

    async def spy_repair_chunk(chunk, target_lang_name, model_name, target_lang_code=None):
        captured_lang_codes.append(target_lang_code)
        return await real_repair_chunk(
            chunk, target_lang_name, model_name, target_lang_code=target_lang_code
        )

    fenced_reply = (
        "```\n"
        "1| - Ταγματάρχη!\n"
        "- Περίμενε!\n"
        "2| Συνταγματάρχη!\n"
        "```\n"
        "All lines fixed."
    )

    with (
        patch.object(srs, "_repair_chunk", side_effect=spy_repair_chunk),
        patch("adk_agents.llm_factory.generate", _Recorder(reply=fenced_reply)),
    ):
        from utils.jobs_manager import create_job
        job_id = create_job("script_repair", project_name=project)
        await srs.repair_project_scripts(job_id, project, model="fake-model", export=False)

    assert captured_lang_codes == ["el"]
    result = jobs[job_id].result
    assert result["lines_repaired"] == 2
    assert result["lines_flagged"] == 0
    ep = storage.load_episode(project, "S01E01")["data"]
    assert ep[0]["translated"] == "- Ταγματάρχη!\n- Περίμενε!"
    assert ep[1]["translated"] == "Συνταγματάρχη!"
    assert "```" not in ep[1]["translated"]
    assert "All lines fixed" not in ep[1]["translated"]


@pytest.mark.asyncio
async def test_repair_project_scripts_accepts_visual_twin_reply_and_rejects_unmapped_fragment(project):
    _seed(project, {
        "S01E01": [
            ("I don't know what happened.", "Δεν ξέρω τι έγινה."),
            ("Can you hear me?", "Με ακούσετה;"),
        ]
    })

    # Line 1 reply has Latin 'v' (U+0076) visual twin; line 2 reply has unmapped 'she' fragment.
    recorder = _Recorder(reply="1| Δεv ξέρω τι έγινε.\n2| Με ακούsheτε;")
    with patch("adk_agents.llm_factory.generate", recorder):
        from utils.jobs_manager import create_job
        job_id = create_job("script_repair", project_name=project)
        await srs.repair_project_scripts(job_id, project, model="fake-model", export=False)

    result = jobs[job_id].result
    assert result["lines_repaired"] == 1
    assert result["lines_flagged"] == 1
    ep = storage.load_episode(project, "S01E01")["data"]
    assert ep[0]["translated"] == "Δεν ξέρω τι έγινε."
    assert ep[0]["translations"]["el"] == "Δεν ξέρω τι έγινε."
    assert not ep[0].get("needs_review")
    assert ep[1]["translated"] == "Με ακούσετה;"
    assert ep[1]["needs_review"] is True




