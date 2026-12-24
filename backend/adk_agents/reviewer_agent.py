"""
Reviewer Agent -- LLM-as-judge for translation quality assessment.

Scores translations on multiple dimensions and flags problems.
Uses a cheaper/smaller model than the translator for cost efficiency.

Scoring dimensions:
  - glossary: Correct use of glossary translations
  - naturalness: Reads like native target language, not machine translation
  - gender: Gendered forms (articles, adjectives, verbs) match the speaker
  - length: Appropriate length for subtitle display (CPS)
  - tone: Formality/register matches the source
"""

from google.adk.agents import Agent
from .llm_factory import create_model
from typing import Dict, List, Optional
from utils.cache_manager import glossary_term_sort_key
from utils.character_profiles import PERSON_TYPES
from utils.translation_rules import _is_greek
from utils.structured_output import ReviewResponse, use_structured_output


def _is_person_term(term_entry: Dict) -> bool:
    """Return True when a glossary entry's normalized type is a person/character type."""
    term_type = term_entry.get("type") if isinstance(term_entry, dict) else None
    return isinstance(term_type, str) and term_type.strip().lower() in PERSON_TYPES


def _build_glossary_ref(glossary: Dict, max_terms: int = 30) -> str:
    """Build a compact glossary reference for the reviewer.

    Only includes the most relevant terms (person/character names first,
    then other types) in canonical sort order to stay within token budget
    and maximize prompt prefix stability.
    """
    if not glossary or not glossary.get("terms"):
        return "(none)"

    terms = glossary["terms"]

    # Prioritize person/character names — highest mistranslation risk — in canonical order
    persons = sorted((t for t in terms if _is_person_term(t)), key=glossary_term_sort_key)
    others = sorted((t for t in terms if not _is_person_term(t)), key=glossary_term_sort_key)
    ordered = persons + others

    lines = []
    for t in ordered[:max_terms]:
        src = t.get("term", "")
        tgt = t.get("translation", src)
        gender = t.get("gender", "")
        raw_type = t.get("type")
        t_type = raw_type.strip() if isinstance(raw_type, str) else ""
        keep = " [KEEP]" if t.get("keep_original") else ""
        meta_parts = []
        if t_type and t_type.lower() != "other":
            meta_parts.append(t_type)
        if gender and gender not in ("n/a", "unknown", ""):
            meta_parts.append(gender)
        meta_str = f" ({', '.join(meta_parts)})" if meta_parts else ""
        lines.append(f"- {src} -> {tgt}{meta_str}{keep}")

    return "\n".join(lines)


def build_reviewer_instruction(
    target_language: str = "Greek",
    glossary: Optional[Dict] = None,
    *,
    include_glossary: bool = True,
    structured: bool = False,
) -> str:
    """Build the reviewer scoring rubric and output rules, with Greek rules gated to Greek targets.

    When ``include_glossary`` is False (e.g., when reusing a cached project bible
    via ``request_rules``), omits the inline glossary block while keeping all
    reviewer scoring criteria and output requirements.
    """
    is_greek = _is_greek(target_language)

    if is_greek:
        dimensions = """- glossary: Does it use the correct glossary terms declined into the grammatically correct case (Nominative, Genitive, Accusative, Vocative) with agreeing articles (ο/του/τον, η/της/την, το/του/το)? (1.0 = perfect inflected match; < 0.70 = raw nominative lemma forced into an inflected clause)
- naturalness: Does it read like natural spoken Modern Greek (δημοτική)? Are English conversational idioms ("fair enough", "give me a break", "come on", "you know", "cut it out", "my bad", etc.) adapted into natural spoken Greek idioms rather than literal calques? (1.0 = fluent native demotic Greek; < 0.80 = stiff machine translation / literal calque)
- gender: Are gendered forms (articles, adjectives, participles, verb forms) grammatically aligned with the speaker and referent? (1.0 = all correct)
- length: Is it an appropriate length and reading speed for subtitle display (CPS <= 17, CPL <= 42, <= 2 lines)? (1.0 = good CPS/CPL)
- tone: Does the formality/register match the source dialogue and character voice (e.g., formal πληθυντικός ευγενείας vs familiar ενικός)? (1.0 = perfect match)"""
        lang_rules = f"""- The "suggestion" field must contain a complete corrected translation in natural Demotic Greek, not just a note.
- Enforce Greek morphology: do NOT accept raw nominative glossary lemmas in inflected positions. Words must decline naturally according to their syntactic role in the sentence.
- Prioritize spoken Demotic Greek naturalness: penalize word-for-word calques of English idioms and phrasal verbs.
- Be strict about gender and number correctness -- {target_language} requires matching gender/case for articles, adjectives, and verb forms.
- Japanese names in Greek (anime and other Japanese works only): the accent (τόνος) goes on the first syllable (e.g. Tanjiro -> Τάντζιρο, NOT Ταντζίρο; Zenitsu -> Ζένιτσου; Nezuko -> Νέζουκο), and on the third syllable from the end in names of four or more syllables (Inosuke -> Ινόσουκε)."""
    else:
        dimensions = f"""- glossary: Does it use the correct glossary terms with proper grammatical agreement in {target_language}? (1.0 = accurate match; < 0.70 = wrong or ungrammatical glossary term)
- naturalness: Does it read like natural spoken {target_language} rather than stiff or literal translation? (1.0 = fluent native dialogue; < 0.80 = literal calque or awkward phrasing)
- gender: Are gendered/inflected forms grammatically aligned with the speaker and referent? (1.0 = all correct)
- length: Is it an appropriate length and reading speed for subtitle display (CPS <= 17, CPL <= 42, <= 2 lines)? (1.0 = good CPS/CPL)
- tone: Does the formality/register match the source dialogue and character voice? (1.0 = perfect match)"""
        lang_rules = f"""- The "suggestion" field must contain a complete corrected translation in natural {target_language}, not just a note.
- Be strict about grammatical agreement, idiomatic naturalness, and register in {target_language}."""

    if structured:
        output_format = 'Return a JSON object `{"items": [...]}` matching the response schema (use `{"items": []}` if all lines pass).'
        empty_rule = '- If everything looks good, return `{"items": []}`.'
    else:
        output_format = """Output ONLY a JSON array -- no commentary, no markdown fencing, no extra text:
[
  {"index": 1, "scores": {"glossary": 0.9, "naturalness": 0.8, "gender": 1.0, "length": 0.7, "tone": 0.9}, "issues": "brief description of the problem", "suggestion": "corrected translation"}
]"""
        empty_rule = "- If everything looks good, output an empty array: []"

    base = f"""You are a {target_language} subtitle translation quality reviewer.

For each source/translation pair you receive, score on these dimensions (0.0 to 1.0):
{dimensions}

{output_format}

Rules:
- Only include entries where ANY score is below 0.85.
- If all scores are >= 0.85 for a line, omit it entirely.
{empty_rule}
{lang_rules}
- Flag untranslated words left in the source language unless they are marked [KEEP] in the glossary."""
    if not include_glossary:
        return base
    return f"{base}\n\nGlossary reference:\n{_build_glossary_ref(glossary)}"


def create_reviewer_agent(
    model_name: str = "gemini-flash-lite-latest",
    target_language: str = "Greek",
    glossary: Dict = None,
    temperature: Optional[float] = None,
) -> Agent:
    """Create a Reviewer Agent that scores translation quality.

    Uses a low temperature for consistent, deterministic scoring.
    Designed to run on Flash (cheap, fast) rather than Pro.
    """
    structured = use_structured_output(model_name)
    instruction = build_reviewer_instruction(
        target_language=target_language,
        glossary=glossary,
        structured=structured,
    )

    return Agent(
        name="ReviewerAgent",
        model=create_model(
            model_name,
            temperature=temperature,
            response_schema=ReviewResponse if structured else None,
            role="review",
        ),
        instruction=instruction,
        tools=[],
        output_key="review_result",
    )


def build_review_prompt(
    line_pairs: List[Dict],
    target_language: str = "Greek",
) -> str:
    """Build a compact review prompt for a batch of source/translation pairs.

    Args:
        line_pairs: List of dicts with 'index', 'original', 'translated' keys.
        target_language: Target language name for context.
    """
    numbered = []
    for pair in line_pairs:
        idx = pair["index"]
        orig = pair["original"]
        trans = pair["translated"]
        numbered.append(f"{idx}| EN: {orig}\n   {target_language[:2].upper()}: {trans}")

    return f"Review these {target_language} subtitle translations:\n\n" + "\n".join(numbered)
