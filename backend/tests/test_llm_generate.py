import pytest
from unittest.mock import MagicMock, patch, AsyncMock
from adk_agents.llm_factory import generate, resolve_thinking_budget


@pytest.mark.asyncio
async def test_generate_cloud_path():
    """Cloud models route through generate_cached with role/thinking plumbed."""
    with patch("services.cached_translator.generate_cached", new_callable=AsyncMock) as mock_gen:
        mock_gen.return_value = "Cloud Response"

        resp = await generate("gemini-3.1-flash-lite", "Hello", role="translation")

        assert resp == "Cloud Response"
        mock_gen.assert_called_once()
        _, kwargs = mock_gen.call_args
        assert kwargs["user_prompt"] == "Hello"
        assert kwargs["model"] == "gemini-3.1-flash-lite"
        # D2: mechanical role -> thinking disabled.
        assert kwargs["thinking_budget"] == 0
        assert kwargs["role"] == "translation"


@pytest.mark.asyncio
async def test_generate_strips_reasoning():
    """Generate strips thinking blocks from the output."""
    with patch("services.cached_translator.generate_cached", new_callable=AsyncMock) as mock_gen:
        mock_gen.return_value = "<think>internal thoughts</think>Final Output"

        resp = await generate("gemini-2.5-flash", "Hello", role="translation")
        assert resp == "Final Output"


def test_thinking_budget_defaults(monkeypatch):
    """Mechanical roles (including glossary) default to 0 (off); judgment roles keep the model default."""
    assert resolve_thinking_budget("translation") == 0
    assert resolve_thinking_budget("repair") == 0
    assert resolve_thinking_budget("summary") == 0
    assert resolve_thinking_budget("glossary") == 0
    assert resolve_thinking_budget("review") == 0
    assert resolve_thinking_budget(None) is None

    # Global config override still applies to glossary role
    monkeypatch.setattr(
        "utils.storage.load_global_config",
        lambda: {"thinking_budgets": {"glossary": 512}},
    )
    assert resolve_thinking_budget("glossary") == 512


def test_telemetry_extract_usage_shapes():
    """extract_usage extracts token counts from genai response shape."""
    from utils.telemetry import extract_usage

    genai_resp = MagicMock(spec=["usage_metadata"])
    genai_resp.usage_metadata = MagicMock(
        prompt_token_count=100, candidates_token_count=50,
        thoughts_token_count=25, cached_content_token_count=80,
    )
    u = extract_usage(genai_resp)
    assert u == {"prompt_tokens": 100, "output_tokens": 50,
                 "thoughts_tokens": 25, "cached_tokens": 80}


def test_thinking_budget_profile_and_context_defaults_and_overrides(monkeypatch):
    """profile and context default to 0, research remains unbounded (None), and overrides work."""
    monkeypatch.setattr("utils.storage.load_global_config", lambda: {})
    assert resolve_thinking_budget("profile") == 0
    assert resolve_thinking_budget("context") == 0
    assert resolve_thinking_budget("research") is None

    monkeypatch.setattr(
        "utils.storage.load_global_config",
        lambda: {"thinking_budgets": {"profile": 256, "context": 128}},
    )
    assert resolve_thinking_budget("profile") == 256
    assert resolve_thinking_budget("context") == 128
    assert resolve_thinking_budget("research") is None


def test_profile_agent_structured_output_toggle(monkeypatch):
    from adk_agents.profile_agent import (
        CharacterProfilesResponse,
        create_profile_agent,
    )

    monkeypatch.setattr("utils.storage.load_global_config", lambda: {"structured_output_enabled": True})
    agent_structured = create_profile_agent(model_name="gemini-2.5-flash", target_language="Spanish")
    gen_cfg = getattr(agent_structured.model, "generation_config", {})
    assert gen_cfg.get("response_schema") is CharacterProfilesResponse
    assert gen_cfg.get("response_mime_type") == "application/json"
    assert '"CharacterName"' not in agent_structured.instruction

    monkeypatch.setattr("utils.storage.load_global_config", lambda: {"structured_output_enabled": False})
    agent_plain = create_profile_agent(model_name="gemini-2.5-flash", target_language="Spanish")
    gen_cfg_plain = getattr(agent_plain.model, "generation_config", {})
    assert "response_schema" not in gen_cfg_plain
    assert '"profiles"' in agent_plain.instruction


def test_cartographer_agent_structured_json_and_no_xml_or_quote(monkeypatch):
    from adk_agents.cartographer_agent import (
        GlossaryExtractionResponse,
        GlossaryTermItem,
        create_cartographer_agent,
    )

    assert "context_quote" not in GlossaryTermItem.model_fields

    monkeypatch.setattr("utils.storage.load_global_config", lambda: {"structured_output_enabled": True})
    agent_structured = create_cartographer_agent(model_name="gemini-2.5-flash", target_language="French")
    gen_cfg = getattr(agent_structured.model, "generation_config", {})
    assert gen_cfg.get("response_schema") is GlossaryExtractionResponse
    assert gen_cfg.get("response_mime_type") == "application/json"
    assert "<glossary>" not in agent_structured.instruction
    assert "<term>" not in agent_structured.instruction
    assert "context_quote" not in agent_structured.instruction

    monkeypatch.setattr("utils.storage.load_global_config", lambda: {"structured_output_enabled": False})
    agent_plain = create_cartographer_agent(model_name="gemini-2.5-flash", target_language="French")
    gen_cfg_plain = getattr(agent_plain.model, "generation_config", {})
    assert "response_schema" not in gen_cfg_plain
    assert "<glossary>" not in agent_plain.instruction
    assert "context_quote" not in agent_plain.instruction
    assert '"terms"' in agent_plain.instruction


@pytest.mark.asyncio
async def test_enhance_context_guide_uses_target_language_without_hardcoded_greek(monkeypatch):
    from adk_agents import operations

    captured = {}

    async def fake_run(agent, prompt, **kwargs):
        captured["prompt"] = prompt
        return "TONE: Lighthearted."

    monkeypatch.setattr(operations, "create_model", lambda *a, **kw: "gemini-2.5-flash")
    monkeypatch.setattr(operations, "Agent", lambda **kw: object())
    monkeypatch.setattr(operations, "run_adk_agent_rate_limited", fake_run)

    guide, debug = await operations.enhance_context_guide_adk(
        "Research notes", "Spy x Family", target_language="Spanish", model_name="gemini-2.5-flash"
    )
    assert guide == "TONE: Lighthearted."
    assert "casual/street spoken Spanish" in captured["prompt"]
    assert "Greek" not in captured["prompt"]


def test_parse_glossary_backward_compat_and_attach_local_quotes():
    from utils.llm_utils import attach_local_quotes, parse_glossary_from_text

    # Legacy XML parsing remains intact
    xml_resp = """<glossary><term>
    <source>Winterfell</source>
    <translation>Γουίντερφελ</translation>
    <description>Castle</description>
    <context_quote>There must always be a Stark in Winterfell.</context_quote>
    <type>location</type>
    <gender>neuter</gender>
    <case_sensitive>true</case_sensitive>
    <keep_original>false</keep_original>
    </term></glossary>"""
    parsed_xml = parse_glossary_from_text(xml_resp)
    assert len(parsed_xml["terms"]) == 1
    assert parsed_xml["terms"][0]["term"] == "Winterfell"
    assert parsed_xml["terms"][0]["context_quote"] == "There must always be a Stark in Winterfell."

    # Local quote lookup populates missing quotes case-insensitively without clobbering existing ones
    terms = [
        {"term": "Winterfell", "translation": "Γουίντερφελ"},
        {"term": "Cap", "translation": "Καπ"},
        {"term": "Existing", "translation": "Υπάρχον", "context_quote": "Already quoted."},
        {"term": "Unmatched", "translation": "Άγνωστο"},
    ]
    lines = [
        "We must escape the city now.",
        "Hey cap, watch out!",
        "There must always be a Stark in WINTERFELL.",
    ]
    attach_local_quotes(terms, lines, field="context_quote")
    assert terms[0]["context_quote"] == "There must always be a Stark in WINTERFELL."
    assert terms[1]["context_quote"] == "Hey cap, watch out!"
    assert terms[2]["context_quote"] == "Already quoted."
    assert "context_quote" not in terms[3]

