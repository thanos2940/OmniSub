"""Project-wide wrong-alphabet repair (see utils/script_guard.py).

Backfill for episodes translated before the script guard existed, and the manual
"fix this show" action in the UI. Two stages, cheapest first:

1. **Deterministic scrub** — visual-twin characters are rewritten for zero tokens.
2. **One batched repair call per chunk** — everything the twin table can't resolve
   is gathered across the *whole project* and sent together, so a show with 193 bad
   lines spread over 55 episodes costs ~3 requests, not 55 and certainly not 193.

Lines the model doesn't return, or returns with anything ``unit_finalizer`` still
objects to (wrong script, a dropped glossary term, changed tags), stay flagged
``needs_review`` rather than being silently accepted. Passthrough cues (karaoke,
drawings, signs without words) keep their authored text and are never looked at.
"""

import asyncio
import logging
from typing import Any, Dict, List, Optional, Set

from utils import storage
from utils.jobs_manager import update_job
from utils.language_codes import to_code
from utils.qc_funnel import (
    FOREIGN_SCRIPT_NOTE_PATTERNS,
    build_validation_kwargs,
    reconcile_review_flags,
)
from utils.rate_limiter import DailyLimitExhausted, active_model_var
from utils.script_guard import foreign_issues, scrub_rows

logger = logging.getLogger(__name__)

# Lines per model request. Big enough that a whole show is a handful of calls,
# small enough that the numbered response stays reliably aligned.
DEFAULT_CHUNK_SIZE = 60

_REVIEW_NOTE = "Wrong-script characters in translation"


def _scrubbed_text(row: Dict, target_code: str) -> Optional[str]:
    """The text ``scrub_rows`` reads and rewrites in ``row`` (the target is the primary language here)."""
    current = (row.get("translations", {}) or {}).get(target_code)
    return row.get("translated") if current is None else current


def collect_project_issues(project_name: str, target_code: str, translate_lyrics: Optional[bool] = None) -> Dict:
    """Scrub every episode deterministically and report what is left.

    Returns ``{"episodes": {ep: rows}, "chars_fixed": int, "tickets": [...]}``
    where each ticket carries the episode/line it came from so a batched response
    can be routed back. A row the scrub cleaned completely loses its wrong-script
    review note. Nothing is written to disk here. ``translate_lyrics`` defaults to
    the project's own setting.
    """
    from services.translation.cue_dedup import is_passthrough_cue, resolve_translate_lyrics
    if translate_lyrics is None:
        translate_lyrics = resolve_translate_lyrics(storage.load_effective_project_metadata(project_name))
    episodes: Dict[str, List[Dict]] = {}
    tickets: List[Dict] = []
    chars_fixed = 0

    for ep_name in storage.list_translated_episodes(project_name):
        ep_data = storage.load_episode(project_name, ep_name)
        if not ep_data or not ep_data.get("data"):
            continue
        rows = ep_data["data"]
        before = [_scrubbed_text(row, target_code) for row in rows]
        n_fixed = scrub_rows(rows, target_code, target_code, translate_lyrics=translate_lyrics)

        ep_tickets = []
        for i, row in enumerate(rows):
            current = ((row.get("translations", {}) or {}).get(target_code)
                       or row.get("translated") or "")
            if not current or is_passthrough_cue(row, translate_lyrics=translate_lyrics):
                continue
            issues = foreign_issues(row.get("original") or "", current, target_code)
            if issues:
                ep_tickets.append({
                    "episode": ep_name, "index": i,
                    "source": row.get("original") or "", "current": current,
                    "issues": issues,
                })
            elif (
                _scrubbed_text(row, target_code) != before[i]
                and row.get("needs_review") and row.get("review_issues")
            ):
                # The scrub alone cleaned this line: only its wrong-script note is outdated.
                reconcile_review_flags(
                    row,
                    resolved_issues=[_REVIEW_NOTE],
                    resolved_patterns=FOREIGN_SCRIPT_NOTE_PATTERNS,
                )

        if n_fixed or ep_tickets:
            episodes[ep_name] = rows
            chars_fixed += n_fixed
            tickets.extend(ep_tickets)

    return {"episodes": episodes, "chars_fixed": chars_fixed, "tickets": tickets}


async def _repair_chunk(
    chunk: List[Dict],
    target_lang_name: str,
    model_name: str,
    target_lang_code: Optional[str] = None,
    glossary_kwargs: Optional[Dict[str, Any]] = None,
) -> Dict[int, str]:
    """One model call for a whole chunk. Returns ``{item_number: corrected_text}``.

    ``glossary_kwargs``: the project's glossary index (``build_validation_kwargs``); the terms the chunk's
    lines need go into the prompt.
    """
    from adk_agents.llm_factory import generate
    from utils.llm_utils import parse_translations_from_text, strip_reasoning_blocks
    from utils.cue_breaks import restore_cue_breaks
    from utils.qc_funnel import build_repair_prompt_items

    prompt = build_repair_prompt_items(chunk, target_lang_name, **(glossary_kwargs or {}))
    source_lines = [item.get("source") or "" for item in chunk]
    resolved_lang_code = target_lang_code or (to_code(target_lang_name) if target_lang_name else None)

    def by_number(parsed: List[Dict]) -> Dict[int, str]:
        return {
            p["index"]: restore_cue_breaks(
                (p["text"] or "").strip(),
                source_lines[p["index"] - 1] if 1 <= p["index"] <= len(source_lines) else "",
            )
            for p in parsed
        }

    from services import agy_llm
    if agy_llm.agent_mode():
        # Agent mode: the agent CLI corrects the lines (the Gemini API only for a prompt its filter refuses).
        from services import agent_prompts as ap
        response = await agy_llm.acomplete(ap.repair_prompt(prompt), purpose="script_repair")
        parsed = parse_translations_from_text(
            strip_reasoning_blocks(response or ""),
            source_lines=source_lines,
            target_lang=target_lang_name,
            target_lang_code=resolved_lang_code,
        )
        return by_number(parsed)

    response = await generate(
        model_name=model_name,
        prompt=prompt,
        system_instruction=f"You are a meticulous {target_lang_name} subtitle corrector.",
        role="repair",
    )
    parsed = parse_translations_from_text(
        strip_reasoning_blocks(response or ""),
        source_lines=source_lines,
        target_lang=target_lang_name,
        target_lang_code=resolved_lang_code,
    )
    return by_number(parsed)


async def repair_project_scripts(
    job_id: str,
    project_name: str,
    model: Optional[str] = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    export: bool = True,
    use_llm: bool = True,
) -> None:
    """Job body: scrub, batch-repair, save, re-export.

    With ``use_llm=False`` only the deterministic stage runs and the remainder is
    flagged for review — zero requests, zero tokens.
    """
    update_job(job_id, status="running", progress=0.0, message="Scanning translations...")
    try:
        # With what it inherits from its series; read only, never saved back.
        proj_meta = await asyncio.to_thread(storage.load_effective_project_metadata, project_name)
        if not proj_meta:
            update_job(job_id, status="failed", message="Project not found")
            return

        target_lang = proj_meta.get("target_language", "Greek")
        target_code = to_code(target_lang)

        from services.translation.cue_dedup import resolve_translate_lyrics
        found = await asyncio.to_thread(
            collect_project_issues, project_name, target_code, resolve_translate_lyrics(proj_meta)
        )
        episodes, tickets = found["episodes"], found["tickets"]
        chars_fixed = found["chars_fixed"]

        if not episodes:
            update_job(job_id, status="completed", progress=100.0,
                       message="No wrong-alphabet characters found",
                       result={"chars_fixed": 0, "lines_repaired": 0, "lines_flagged": 0,
                               "requests": 0, "episodes_changed": 0})
            return

        update_job(job_id, progress=15.0,
                   message=f"Fixed {chars_fixed} look-alike character(s); {len(tickets)} line(s) need the model",
                   log=f"{project_name}: deterministic pass fixed {chars_fixed} character(s) in "
                       f"{len(episodes)} episode(s); {len(tickets)} line(s) ticketed")

        repaired = 0
        requests_made = 0
        if tickets and use_llm:
            if not model:
                from utils.model_resolver import resolve_model
                model = resolve_model("reconciliation", proj_meta)
            active_model_var.set(model)

            from services.unit_finalizer import finalize_units, finalizer_options
            glossary = proj_meta.get("glossary")
            vocab: Optional[Set[str]] = None
            repair_kwargs: Dict[str, Any] = {}
            if isinstance(glossary, dict) and glossary.get("terms"):
                try:
                    from utils.glossary_judgment import project_vocabulary
                    vocab = await asyncio.to_thread(project_vocabulary, project_name)
                except Exception:
                    vocab = None
                repair_kwargs["glossary_kwargs"] = build_validation_kwargs(glossary, target_code, vocab)
            options = finalizer_options(proj_meta, storage.load_global_config() or {}, vocab=vocab)
            options["fix_script"] = True   # what this job is for, also when the guard is off elsewhere

            chunks = [tickets[i:i + chunk_size] for i in range(0, len(tickets), chunk_size)]
            update_job(job_id, log=f"{project_name}: repairing {len(tickets)} line(s) in "
                                   f"{len(chunks)} batched request(s) (model: {model})")

            for c_i, chunk in enumerate(chunks):
                try:
                    by_item = await _repair_chunk(
                        chunk,
                        target_lang,
                        model,
                        target_lang_code=target_code,
                        **repair_kwargs,
                    )
                    requests_made += 1
                except DailyLimitExhausted:
                    update_job(job_id, log="Daily model quota exhausted — remaining lines stay flagged for review")
                    break
                except Exception as e:
                    update_job(job_id, log=f"Repair batch {c_i + 1} failed (lines stay flagged): {e}")
                    continue

                finals, residual = finalize_units(
                    {n: ticket["source"] for n, ticket in enumerate(chunk, start=1)},
                    {n: by_item.get(n) or "" for n in range(1, len(chunk) + 1)},
                    target_code,
                    target_lang,
                    **options,
                )
                for n, ticket in enumerate(chunk, start=1):
                    new_text = finals.get(n) or ""
                    # Only accept a correction that passes the full per-line validator.
                    if not new_text or residual.get(n):
                        continue
                    row = episodes[ticket["episode"]][ticket["index"]]
                    row.setdefault("translations", {})[target_code] = new_text
                    row["translated"] = new_text
                    reconcile_review_flags(
                        row,
                        resolved_issues=[_REVIEW_NOTE, *(ticket.get("issues") or [])],
                        resolved_patterns=FOREIGN_SCRIPT_NOTE_PATTERNS,
                    )
                    ticket["repaired"] = True
                    repaired += 1

                update_job(job_id, progress=15.0 + 65.0 * (c_i + 1) / len(chunks),
                           message=f"Repaired {repaired}/{len(tickets)} line(s) in {requests_made} request(s)")

        # Whatever is still contaminated goes to the review queue instead of shipping.
        flagged = 0
        for ticket in tickets:
            if ticket.get("repaired"):
                continue
            row = episodes[ticket["episode"]][ticket["index"]]
            reconcile_review_flags(row, residual_issues=[_REVIEW_NOTE])
            flagged += 1

        update_job(job_id, progress=85.0, message="Saving episodes...")

        def _persist() -> int:
            from services.translation_service import auto_export_translated_subtitle
            changed = 0
            for ep_name, rows in episodes.items():
                ep_meta = storage.load_episode_metadata(project_name, ep_name) or {}
                storage.save_episode(project_name, ep_name, rows, ep_meta)
                changed += 1
                if export:
                    auto_export_translated_subtitle(project_name, ep_name, rows, ep_meta)
            return changed

        episodes_changed = await asyncio.to_thread(_persist)

        # needs_review counts moved — drop the cached global queue so the badge refreshes.
        try:
            from routers.review import _global_review_cache
            _global_review_cache["ts"] = 0.0
        except Exception:
            pass

        update_job(
            job_id, status="completed", progress=100.0,
            message=(f"Fixed {chars_fixed} character(s), repaired {repaired} line(s) "
                     f"in {requests_made} request(s), flagged {flagged} for review"),
            result={
                "chars_fixed": chars_fixed,
                "lines_repaired": repaired,
                "lines_flagged": flagged,
                "requests": requests_made,
                "episodes_changed": episodes_changed,
            },
        )
    except Exception as e:
        logger.error(f"Script repair failed for {project_name}: {e}", exc_info=True)
        update_job(job_id, status="failed", message=f"Script repair failed: {e}")
