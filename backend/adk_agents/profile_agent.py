"""
Character Profile Agent — Analyzes subtitles to generate character voice profiles.

Given a sample of subtitle text and a glossary of character names, determines
each character's gender, formality level, speech patterns, and verbal tics.

This information is critical for Greek (and other gendered languages) where
adjectives, articles, and verb forms differ by speaker gender.
"""

from typing import List, Optional
from pydantic import BaseModel, Field
from google.adk.agents import Agent
from .llm_factory import create_model
from utils.structured_output import use_structured_output


class CharacterProfileItem(BaseModel):
    name: str = Field(description="Character name")
    gender: str = Field(default="unknown", description="masculine|feminine|neuter|unknown")
    formality: str = Field(default="mixed", description="formal|informal|mixed")
    speech_patterns: str = Field(default="", description="Brief description of their speaking style (max 100 chars)")
    verbal_tics: List[str] = Field(default_factory=list, description="Catchphrases or repeated expressions (max 5)")


class CharacterProfilesResponse(BaseModel):
    profiles: List[CharacterProfileItem] = Field(default_factory=list)


def _build_profile_instruction(target_language: str, use_schema: bool) -> str:
    base = (
        f"You are analyzing subtitle dialogue to build character profiles for {target_language} translation.\n\n"
        "For each character who has dialogue in the text, determine:\n"
        "- gender: \"masculine\", \"feminine\", \"neuter\", or \"unknown\"\n"
        "- formality: \"formal\", \"informal\", or \"mixed\" (how they speak to others)\n"
        "- speech_patterns: brief description of their speaking style (max 100 chars)\n"
        "- verbal_tics: list of catchphrases or repeated expressions (max 5)\n\n"
    )
    if not use_schema:
        base += (
            "Output ONLY a JSON object — no commentary, no markdown fencing:\n"
            "{\n"
            "  \"profiles\": [\n"
            "    {\"name\": \"CharacterName\", \"gender\": \"feminine\", \"formality\": \"informal\", "
            "\"speech_patterns\": \"calm, understated, dry humor\", \"verbal_tics\": [\"That takes me back\"]}\n"
            "  ]\n"
            "}\n\n"
        )
    base += (
        "Rules:\n"
        "- Only include characters with enough dialogue to assess (at least 3 lines).\n"
        "- Determine gender from context clues: pronouns used about them, gendered adjectives in source text, character descriptions.\n"
        "- For anime characters, consider Japanese naming conventions and honorific usage as gender clues.\n"
        "- Skip characters who are only mentioned but never speak.\n"
        "- If gender cannot be determined, use \"unknown\" — do NOT guess randomly."
    )
    return base


def create_profile_agent(
    model_name: str = "gemini-flash-lite-latest",
    target_language: str = "Greek",
    temperature: Optional[float] = None,
) -> Agent:
    """Create an agent that analyzes subtitle text for character voice profiles.

    The agent receives subtitle text and a list of character names, then
    outputs structured character profiles with gender, formality,
    and speech pattern information.
    """
    structured = use_structured_output(model_name)
    return Agent(
        name="CharacterProfileAgent",
        model=create_model(
            model_name,
            temperature=temperature,
            response_schema=CharacterProfilesResponse if structured else None,
            role="profile",
        ),
        instruction=_build_profile_instruction(target_language, use_schema=structured),
        tools=[],
        output_key="profile_result",
    )


def build_profile_prompt(
    subtitle_text: str,
    character_names: list,
    show_name: str = "",
) -> str:
    """Build a prompt for the profile agent.

    Args:
        subtitle_text: Sample subtitle lines (ideally from first 1-2 episodes).
        character_names: Known character names from glossary.
        show_name: Name of the show/movie for context.
    """
    names_section = ""
    if character_names:
        names_section = f"\nKnown characters: {', '.join(character_names)}\n"

    show_section = f"\nShow: {show_name}\n" if show_name else ""

    return f"""Analyze these subtitles and generate character voice profiles.
{show_section}{names_section}
Subtitle text:

{subtitle_text}"""
