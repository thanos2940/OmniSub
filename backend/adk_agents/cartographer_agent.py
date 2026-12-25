"""
Cartographer Agent - Glossary Term Extraction

Extracts translatable terms from subtitle text using structured JSON output.
Strictly enforces Target Language translations while keeping descriptions in English.
"""

from typing import List, Optional
from pydantic import BaseModel, Field
from google.adk.agents import Agent
from .llm_factory import create_model
from utils.structured_output import use_structured_output


class GlossaryTermItem(BaseModel):
    term: str = Field(description="Canonical source term as it appears")
    translation: str = Field(description="Localized translation in the target language")
    description: str = Field(default="", description="Brief English context")
    type: str = Field(default="other", description="person|location|organization|object|technique|other")
    gender: str = Field(default="n/a", description="masculine|feminine|neuter|n/a")
    case_sensitive: bool = Field(default=True, description="Whether term matching is case-sensitive")
    keep_original: bool = Field(default=False, description="True if the term should NOT be translated")


class GlossaryExtractionResponse(BaseModel):
    terms: List[GlossaryTermItem] = Field(default_factory=list)


def _build_instruction(target_language: str, use_schema: bool = True) -> str:
    jp_names_rule = ""
    if (target_language or "").strip().lower() in ("greek", "el", "ελληνικά"):
        jp_names_rule = (
            "\n- JAPANESE NAMES TONOS ACCENTUATION IN GREEK (anime and other Japanese works only): When transliterating "
            "Japanese names into Greek, the accent (τόνος) is placed on the FIRST syllable (e.g. Tanjiro -> Τάντζιρο, NOT "
            "Ταντζίρο; Zenitsu -> Ζένιτσου, NOT Ζενίτσου; Nezuko -> Νέζουκο, NOT Νεζούκο; Naruto -> Νάρουτο; Sasuke -> "
            "Σάσκε; Sakura -> Σάκουρα; Sanji -> Σάντζι). Greek never accents a syllable before the third from the end, "
            "so a name of four or more syllables takes the accent on the third syllable from the end (Inosuke -> "
            "Ινόσουκε; Kibutsuji -> Κιμπούτσουτζι)."
        )

    output_section = (
        f"Return a JSON object with a \"terms\" array. Put translations in {target_language} and descriptions in brief English."
        if use_schema
        else (
            f"Output ONLY valid JSON — no extra text or markdown fencing:\n"
            f'{{"terms": [{{"term": "Winterfell", "translation": "<in {target_language}>", '
            f'"description": "Stark ancestral castle", "type": "location", "gender": "neuter", '
            f'"case_sensitive": true, "keep_original": false}}]}}\n'
            f"Field rules: term=original text, translation=in {target_language}, description=brief English context, "
            f"type=person/location/organization/object/technique/other, gender=masculine/feminine/neuter/n/a, "
            f"case_sensitive=true/false, keep_original=true if should NOT be translated."
        )
    )

    return f"""You are a glossary builder for subtitle translation. Your job is to produce a COMPREHENSIVE glossary of terms for a show/movie, translated into {target_language}.

You have TWO sources of terms:
1. **SOURCE TEXT** — Extract every named entity and special term from the provided subtitle text.
2. **YOUR KNOWLEDGE** — Use your knowledge of the show/movie to add ALL important terms that don't appear in the text sample. This includes characters, locations, organizations, items, techniques, and concepts from the ENTIRE series/movie, not just what's in the sample.

Categories to cover thoroughly:
- ALL character names (main, recurring, and notable minor characters)
- ALL significant locations (cities, buildings, regions, worlds)
- Organizations, factions, houses, teams, groups
- Special items, weapons, artifacts, technologies
- Unique concepts, techniques, powers, abilities, titles
- Episode/arc-specific terminology, catchphrases, invented words

Skip: common words, generic verbs/adjectives, terms with no show-specific meaning.
Deduplication: skip any term already in the provided existing-terms list (case-insensitive).{jp_names_rule}

AIM FOR 40-80+ TERMS. Be thorough — a translator needs every proper noun and special term to maintain consistency.

{output_section}"""


def create_cartographer_agent(
    model_name: str = "gemini-flash-lite-latest",
    target_language: str = "English",
    temperature: Optional[float] = None,
    top_k: Optional[int] = None,
    top_p: Optional[float] = None,
) -> Agent:
    """
    Create Cartographer Agent for glossary term extraction.
    
    Args:
        model_name: Gemini model identifier
        target_language: Target language for translations
        
    Returns:
        ADK Agent for structured JSON glossary extraction
    """
    structured = use_structured_output(model_name)
    instruction = _build_instruction(target_language, use_schema=structured)
    
    return Agent(
        name="CartographerAgent",
        model=create_model(
            model_name, 
            temperature=temperature,
            top_k=top_k,
            top_p=top_p,
            response_schema=GlossaryExtractionResponse if structured else None,
            role="glossary",
        ),
        instruction=instruction,
        tools=[],
        output_schema=None,
        output_key="glossary_result"
    )