"""
ADK Agent Operations - High-level Functions for Omnisub

Provides ADK-based implementations of all agent operations.
Uses ADK Runner for proper session management and observability.
"""

import asyncio
import logging
import re
from uuid import uuid4
from datetime import datetime
from typing import Callable, List, Dict, Tuple, Optional

from google.adk.runners import Runner, types as adk_types
from google.adk.agents import Agent
from .llm_factory import create_model
from .cartographer_agent import create_cartographer_agent
from .research_agent import create_research_agent
from .translator_agent import SYSTEM_GLOSSARY_LIMIT, create_translator_agent
from .glossary_orchestrator import create_glossary_orchestrator
from adk_config.session_service import get_ephemeral_session_service
from utils.llm_utils import strip_reasoning_blocks, parse_glossary_from_text, attach_local_quotes

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _collect_response_text(
    runner: Runner,
    session_id: str,
    prompt: str,
    user_id: str = "default_user",
    is_cancelled: Optional[Callable[[], bool]] = None,
) -> str:
    """Run an agent and collect the full text response.

    Consolidates the repeated async-for-event pattern used across all
    operations into a single reusable helper.
    """
    response_parts: list[str] = []
    async for event in runner.run_async(
        user_id=user_id,
        session_id=session_id,
        new_message=adk_types.Content(
            role="user",
            parts=[adk_types.Part(text=prompt)]
        ),
    ):
        if is_cancelled is not None and is_cancelled():
            raise asyncio.CancelledError()
        if event.content and event.content.parts:
            for part in event.content.parts:
                if part.text:
                    response_parts.append(part.text)
    return "".join(response_parts)


def _make_session_id(prefix: str) -> str:
    """Generate a unique, timestamped session ID."""
    return f"{prefix}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid4().hex[:8]}"


async def _create_session_and_runner(
    agent,
    prefix: str,
    user_id: str = "default_user",
) -> Tuple[Runner, str]:
    """Create a session + runner pair for a one-shot agent execution.

    Uses InMemorySessionService — these runners are stateless and ephemeral.
    """
    session_id = _make_session_id(prefix)
    session_service = get_ephemeral_session_service()
    app_name = f"Omnisub_{session_id}"
    runner = Runner(
        agent=agent,
        app_name=app_name,
        session_service=session_service,
    )
    await session_service.create_session(
        session_id=session_id,
        user_id=user_id,
        app_name=app_name,
    )
    return runner, session_id


async def run_adk_agent_rate_limited(
    agent,
    prompt: str,
    model_name: str,
    prefix: str = "adk",
    user_id: str = "default_user",
    max_retries: int = 3,
    base_delay: float = 2.0,
    max_delay: float = 60.0,
    rate_limiter=None,
    is_cancelled: Optional[Callable[[], bool]] = None,
) -> str:
    """Run an ADK agent through per-model rate limiting with a fresh ephemeral session per attempt.

    Resolves the per-model limiter via ``per_model_rate_limiter.get_limiter(model_name)``
    when ``rate_limiter`` is ``None`` and delegates throttling, 429/503 retries, and
    daily-quota latching to ``rate_limited_call``. Creating a fresh session and runner
    inside the retry factory ensures retried runs never append duplicate user turns to
    an existing session history.
    """
    from utils.api_call_wrapper import rate_limited_call
    from utils.rate_limiter import per_model_rate_limiter

    limiter = (
        rate_limiter
        if rate_limiter is not None
        else per_model_rate_limiter.get_limiter(model_name)
    )

    async def _attempt() -> str:
        if is_cancelled is not None and is_cancelled():
            raise asyncio.CancelledError()
        runner, session_id = await _create_session_and_runner(
            agent, prefix, user_id=user_id
        )
        return await _collect_response_text(
            runner,
            session_id,
            prompt,
            user_id=user_id,
            is_cancelled=is_cancelled,
        )

    return await rate_limited_call(
        _attempt,
        rate_limiter=limiter,
        max_retries=max_retries,
        base_delay=base_delay,
        max_delay=max_delay,
        model_name=model_name,
    )


# ---------------------------------------------------------------------------
# Glossary Generation
# ---------------------------------------------------------------------------

def _stratified_sample(text_lines: List[str], total: int = 400) -> List[str]:
    """Pick a stratified sample spread evenly across all lines.

    Samples anchor points at 0%, 25%, 50%, 75%, and 100% of the list,
    taking a small window around each anchor. This gives much broader
    coverage than a simple [:500] head slice.
    """
    n = len(text_lines)
    if n <= total:
        return text_lines

    # 5 evenly-spaced anchor indices
    anchors = [int(n * frac) for frac in (0.0, 0.25, 0.5, 0.75, 1.0)]
    window = max(1, total // len(anchors))

    seen: set = set()
    sample: List[str] = []
    for anchor in anchors:
        start = max(0, anchor - window // 2)
        end = min(n, start + window)
        for i in range(start, end):
            if i not in seen:
                seen.add(i)
                sample.append(text_lines[i])
                if len(sample) >= total:
                    return sample
    return sample


async def generate_glossary_adk(
    text_lines: List[str],
    show_name: str,
    target_language: str,
    existing_glossary: Optional[Dict] = None,
    model_name: str = "gemini-flash-lite-latest",
    enable_research: bool = False
) -> Tuple[Dict, Dict]:
    """Generate or enhance glossary using ADK agents.

    Returns:
        Tuple of (glossary_dict, debug_info)
    """
    # Stratified sample for better show-wide coverage
    sampled = _stratified_sample(text_lines, total=400) if text_lines else []
    text_sample = "\n".join(sampled)

    existing_terms = [
        t.get("term", "")
        for t in (existing_glossary or {}).get("terms", [])
    ]

    prompt = f"""Show: {show_name}
Target Language: {target_language}

{"Existing terms (DO NOT duplicate): " + ", ".join(existing_terms) if existing_terms else "No existing terms."}

STEP 1: Extract every named entity and special term from the SUBTITLE TEXT below.
STEP 2: Using your knowledge of "{show_name}", add ALL important characters, locations, organizations, items, and concepts from the ENTIRE show/movie — even those not mentioned in this text sample. The sample is only a small slice; the glossary must cover the full series.

Aim for 40-80+ terms total. Be comprehensive — translators need every proper noun and special term.

SUBTITLE TEXT (sample):
{text_sample}"""

    # Create appropriate agent
    if enable_research and show_name:
        agent = create_glossary_orchestrator(
            model_name=model_name,
            enable_research=True,
            target_language=target_language,
        )
    else:
        agent = create_cartographer_agent(
            model_name=model_name,
            target_language=target_language,
        )

    try:
        response_text = await run_adk_agent_rate_limited(
            agent, prompt, model_name=model_name, prefix="glossary"
        )

        # Parse the structured JSON response and attach local quotes from sampled source lines
        glossary_dict = _parse_glossary_from_text(response_text)
        attach_local_quotes(glossary_dict.get("terms", []), sampled, field="context_quote")

        debug_info = {
            "prompt": prompt,
            "response": response_text,
            "model": model_name,
        }
        return glossary_dict, debug_info

    except Exception as e:
        logger.warning(f"generate_glossary_adk failed: {e}")
        return {"terms": []}, {"error": str(e), "prompt": prompt}


# ---------------------------------------------------------------------------
# Research
# ---------------------------------------------------------------------------

async def research_project_adk(
    show_name: str,
    text_sample: List[str],
    target_language: str,
    model_name: str = "gemini-flash-lite-latest"
) -> Tuple[Dict, Dict]:
    """
    Perform web research for a project using ADK ResearchAgent.

    Returns:
        Tuple of (research_data, debug_info)
    """
    text_preview = "\n".join(text_sample[:100]) if text_sample else "No text available"

    prompt = f"""Research the following show for translation purposes:

Show Name: {show_name}
Target Language: {target_language}

Use Google Search to find:
1. Official character names and their {target_language} translations (if available)
2. Location names and their significance
3. Cultural context and key terminology
4. Official romanizations or naming conventions
5. Overall tone and style of the show

Context from subtitles:
{text_preview}

Structure your findings clearly under these headings:
## Characters
## Locations
## Key Terms & Concepts
## Cultural Notes
## Tone & Style"""

    agent = create_research_agent(model_name=model_name)

    try:
        response_text = await run_adk_agent_rate_limited(
            agent, prompt, model_name=model_name, prefix="research"
        )

        # Support XML tag extraction for research findings
        findings_match = re.search(r'<research_findings>(.*?)</research_findings>', response_text, re.DOTALL)
        findings = findings_match.group(1).strip() if findings_match else response_text

        research_data = {
            "findings": findings,
            "show_name": show_name,
            "target_language": target_language,
        }
        debug_info = {
            "prompt": prompt,
            "response": response_text,
            "model": model_name,
        }
        return research_data, debug_info

    except Exception as e:
        logger.warning(f"research_project_adk failed: {e}")
        return {"findings": "", "error": str(e)}, {"error": str(e), "prompt": prompt}


# ---------------------------------------------------------------------------
# Translation
# ---------------------------------------------------------------------------

async def translate_batch_adk(
    text_lines: List[str],
    glossary: Dict,
    target_language: str,
    context_guide: str = "",
    model_name: str = "gemini-flash-lite-latest",
    japanese_work: bool = True,
) -> Tuple[List[str], Dict]:
    """
    Translate batch of subtitle lines using ADK TranslatorAgent.

    Returns:
        Tuple of (translated_lines, debug_info)
    """
    # Flatten multi-line subtitles: replace \n with <br> so each entry stays on one line
    numbered_lines = "\n".join([f"{i+1}: {line.replace(chr(10), '<br>')}" for i, line in enumerate(text_lines)])

    prompt = f"""Translate these subtitles:

{numbered_lines}"""

    agent = create_translator_agent(
        model_name=model_name,
        glossary=glossary,
        target_language=target_language,
        context_guide=context_guide,
        glossary_limit=SYSTEM_GLOSSARY_LIMIT,
        japanese_work=japanese_work,
    )

    try:
        response_text = await run_adk_agent_rate_limited(
            agent, prompt, model_name=model_name, prefix="translate"
        )

        translated_lines = _parse_numbered_output(response_text, len(text_lines))

        debug_info = {
            "prompt": prompt,
            "response": response_text,
            "model": model_name,
        }
        return translated_lines, debug_info

    except Exception as e:
        logger.warning(f"translate_batch_adk failed: {e}")
        return text_lines, {"error": str(e), "prompt": prompt}


# ---------------------------------------------------------------------------
# Context Guide Enhancement
# ---------------------------------------------------------------------------

async def enhance_context_guide_adk(
    research_data: str,
    show_name: str,
    target_language: str = "English",
    model_name: str = "gemini-flash-lite-latest"
) -> Tuple[str, Dict]:
    """Transform research findings into a concise translation style guide."""

    prompt = f"""Write a subtitle translation style guide for "{show_name}" translating into {target_language}.
Max 250 words. Use EXACTLY this structure — no extra sections:

TONE: [one sentence describing overall mood/register tailored for {target_language}]
FORMALITY & REGISTER BOUNDARIES: [formal/informal/mixed — specify which character dynamics use casual/street spoken {target_language} with conversational particles vs who commands respectful/formal address without street slang]
REGISTER: [2-3 bullets for character-specific speech patterns, verbal tics, and social distance]
PROFANITY & MATURITY: [guidance on profanity intensity based on show rating — authentic colloquial equivalents or mild/clean]
CULTURAL: [2-3 bullets for adaptation rules — idioms, honorifics, Japanese conventions when translating to {target_language}]
SPECIAL: [any unique handling rules for this show's specific terminology in {target_language}]

Do NOT list specific name/term translations — those are in the glossary.
Base your guide on this research:

{research_data}"""

    agent = Agent(
        name="ContextGuideAgent",
        model=create_model(model_name, role="context"),
        instruction="Write concise subtitle translation style guides. Output only the guide — no preamble, no commentary.",
        tools=[],
        output_key="context_guide_result",
    )

    try:
        response_text = await run_adk_agent_rate_limited(
            agent, prompt, model_name=model_name, prefix="context"
        )

        if not response_text:
            logger.debug(f"Context Agent returned empty response for '{show_name}'")

        debug_info = {
            "prompt": prompt,
            "response": response_text,
            "model": model_name,
        }
        return response_text, debug_info

    except Exception as e:
        logger.warning(f"enhance_context_guide_adk failed: {e}")
        return "", {"prompt": prompt, "error": str(e)}


# ---------------------------------------------------------------------------
# Parsing Helpers
# ---------------------------------------------------------------------------

def _parse_glossary_from_text(text: str) -> Dict:
    """Parse glossary from AI response text using shared utility."""
    return parse_glossary_from_text(text)


def _parse_numbered_output(text: str, expected_count: int) -> List[str]:
    """Parse numbered translation output into an ordered list.

    Supports (in priority order):
    - Pipe-delimited: ``1| text``  (primary)
    - Colon/dot numbered: ``1: text`` / ``1. text`` with continuation lines
    """
    lines_map: Dict[int, str] = {}
    current_idx: Optional[int] = None

    text = strip_reasoning_blocks(text)

    # Try pipe-delimited first (primary format) — with continuation-line support
    pipe_matches = re.findall(r'^(\d+)\s*\|\s*(.*)', text, re.MULTILINE)
    if pipe_matches:
        current_idx = None
        for line in text.split('\n'):
            stripped = line.strip()
            if not stripped:
                continue
            pipe_m = re.match(r'^(\d+)\s*\|\s*(.*)', stripped)
            if pipe_m:
                current_idx = int(pipe_m.group(1))
                if 1 <= current_idx <= expected_count:
                    lines_map[current_idx] = pipe_m.group(2).strip()
            elif current_idx is not None and current_idx in lines_map:
                # Continuation line — append to current entry
                lines_map[current_idx] += " " + stripped
    else:
        for line in text.split("\n"):
            stripped = line.strip()
            if not stripped:
                continue
            match = re.match(r'^(\d+)\s*[:.]\s*(.*)', stripped)
            if match:
                current_idx = int(match.group(1))
                content = match.group(2).strip()
                if 1 <= current_idx <= expected_count:
                    lines_map[current_idx] = content
            elif current_idx is not None and current_idx in lines_map:
                lines_map[current_idx] += "\n" + stripped

    return [
        lines_map.get(i, "").replace("<br>", "\n")
        for i in range(1, expected_count + 1)
    ]


# ---------------------------------------------------------------------------
# Episode Summary Generation
# ---------------------------------------------------------------------------

async def generate_episode_summary_adk(
    parsed_srt: List[Dict],
    episode_name: str,
    show_name: str,
    model_name: str = "gemini-flash-lite-latest",
) -> str:
    """Generate a compact episode summary for cross-episode context propagation.

    Samples the translated (or original) text, then asks a lightweight agent
    to produce a 2–3 sentence / ≤50-word summary focused on events and
    character developments — not dialogue transcription.

    Reads the English lines: they say what happens without a translation's slips, and English costs about
    half the tokens of most target languages (Greek, Japanese, Arabic). The translation stands in for a line
    without English.

    Args:
        parsed_srt: Full translated episode data.
        episode_name: Episode identifier (e.g. "S01E01 - Opening").
        show_name: Human-readable show/movie title for context.
        model_name: Model to use (Flash is sufficient for summarisation).

    Returns:
        Stripped summary string. Empty string on failure.
    """
    lines = [
        (entry.get("original") or entry.get("translated") or "").strip()
        for entry in parsed_srt
    ]
    lines = [l for l in lines if l]

    if not lines:
        return ""

    # Stratified sample — 60 lines spread across the episode
    sampled = _stratified_sample(lines, total=60)
    text_sample = "\n".join(sampled)

    prompt = (
        f'Summarize episode "{episode_name}" of "{show_name}" in 2-3 sentences (max 50 words).\n'
        f"Focus on: key events, character developments, new terminology introduced.\n"
        f"Do NOT transcribe dialogue — summarize what HAPPENED.\n\n"
        f"Subtitle text:\n{text_sample}"
    )

    from .llm_factory import generate
    try:
        summary = await generate(
            model_name=model_name,
            prompt=prompt,
            system_instruction="Write extremely concise episode summaries for subtitle translation context. Output ONLY the summary text — no labels, no preamble, no markdown.",
            role="summary",
        )
        return summary.strip()
    except Exception as e:
        logger.warning(f"generate_episode_summary_adk failed: {e}")
        return ""
