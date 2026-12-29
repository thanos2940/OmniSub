"""
Translation Pipeline — agent factory for subtitle translation.

When glossary enhancement is skipped (the common case), returns a bare
TranslatorAgent directly — no SequentialAgent wrapper overhead.
When glossary enhancement is requested, wraps both agents in a
SequentialAgent so the Cartographer runs first and its output flows into
the Translator.
"""

from google.adk.agents import Agent, SequentialAgent
from .cartographer_agent import create_cartographer_agent
from .translator_agent import SYSTEM_GLOSSARY_LIMIT, create_translator_agent
from typing import Dict, Optional, Union


def create_translation_pipeline(
    project_name: str,
    target_language: str,
    glossary: Dict,
    context_guide: str = "",
    cartographer_model: str = "gemini-flash-lite-latest",
    translator_model: str = "gemini-flash-lite-latest",
    skip_glossary_step: bool = False,
    temperature: Optional[float] = None,
    top_k: Optional[int] = None,
    top_p: Optional[float] = None,
    japanese_work: bool = True,
    formality_preference: str = "auto",
    custom_instructions: str = "",
) -> Union[Agent, SequentialAgent]:
    """Return a translation agent (or pipeline) for the given configuration.

    Returns a bare TranslatorAgent when skip_glossary_step=True (default for
    batch jobs) to avoid SequentialAgent dispatch overhead.  Returns a
    SequentialAgent(Cartographer → Translator) only when live glossary
    enhancement is requested.
    """
    shared_kwargs = dict(temperature=temperature, top_k=top_k, top_p=top_p)

    # Every caller of the pipeline puts the glossary terms of each batch into its prompt
    # (utils.translation_memory.build_priority_glossary_block), so a long glossary need not be repeated in full.
    translator = create_translator_agent(
        model_name=translator_model,
        glossary=glossary,
        target_language=target_language,
        context_guide=context_guide,
        glossary_limit=SYSTEM_GLOSSARY_LIMIT,
        japanese_work=japanese_work,
        formality_preference=formality_preference,
        custom_instructions=custom_instructions,
        **shared_kwargs,
    )

    if skip_glossary_step:
        # Fast path — no wrapper needed
        return translator

    cartographer = create_cartographer_agent(
        model_name=cartographer_model,
        target_language=target_language,
        **shared_kwargs,
    )

    sanitized_name = "".join(c if c.isalnum() or c == "_" else "_" for c in project_name)
    return SequentialAgent(
        name=f"TranslationPipeline_{sanitized_name}",
        sub_agents=[cartographer, translator],
    )
