"""A long glossary is not repeated in full in every Gemini API request: the translator's instruction keeps up to
SYSTEM_GLOSSARY_LIMIT terms, and past that each batch carries the terms its own lines use."""
from adk_agents.translator_agent import SYSTEM_GLOSSARY_LIMIT, _build_glossary_context, build_translator_instruction
from adk_agents.translation_pipeline import create_translation_pipeline
from utils.translation_memory import build_priority_glossary_block, filter_glossary_for_chunk


def _glossary(n):
    return {"terms": [{"term": f"Name{i}", "translation": f"Όνομα{i}", "type": "character"} for i in range(n)]}


def test_a_short_glossary_stays_in_the_instruction():
    agent = create_translation_pipeline("Show", "Greek", _glossary(10), skip_glossary_step=True)
    assert "Name9|Όνομα9" in agent.instruction


def test_a_long_one_is_left_to_each_batch():
    big = _glossary(SYSTEM_GLOSSARY_LIMIT + 40)
    agent = create_translation_pipeline("Show", "Greek", big, skip_glossary_step=True)
    assert "Name0|" not in agent.instruction and "Priority glossary for this scene" in agent.instruction
    assert len(_build_glossary_context(big, SYSTEM_GLOSSARY_LIMIT)) < len(_build_glossary_context(big)) / 5
    block = build_priority_glossary_block(filter_glossary_for_chunk(big, ["Name7 and Name70 are here."]))
    assert "Name7 -> Όνομα7" in block and "Name70 -> Όνομα70" in block and "Name8 " not in block


def test_the_cached_instruction_keeps_everything():
    # context caching on: the instruction is cached once, and the prompt then names the terms only
    assert "Name99|" in build_translator_instruction("Greek", _glossary(100))
    assert _build_glossary_context(_glossary(100)).count("\n") == 100
