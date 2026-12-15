"""
QC funnel (v2 plan, D6) — quality control ordered by cost.

1. Deterministic validators (zero tokens) scan the translated episode and produce
   repair tickets: inline formatting tags dropped/added, suspicious Latin ratio in a
   non-Latin target (untranslated lines), empty translations for non-empty sources.
2. One **batched repair call** per episode (role="repair", thinking off) fixes all
   ticketed lines together — never one call per line.
3. Anything the repair pass can't fix stays flagged ``needs_review`` for the human.

The deterministic glossary enforcer (utils.glossary_enforcer) runs separately before
this, and conformance/condensation keep their existing passes; this module covers the
validators that previously existed only as ideas.
"""

import logging
import re
from typing import Dict, List, Optional

from utils.language_profiles import get_profile, is_likely_english

logger = logging.getLogger(__name__)

# Inline tags worth preserving verbatim: HTML-ish (<i>, <b>, <font …>) and ASS ({\an8…}).
_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>|\{\\[^}]*\}")
# Case-sensitive ASS line/space escapes (\N, \n, \h) that are markup, not Latin letters.
_ASS_ESCAPE_RE = re.compile(r"\\[Nnh]")

# Sentence-final punctuation across the scripts we target. ';' is the Greek question
# mark; the CJK/Arabic marks let a complete line read as "terminated".
_TERMINAL_CHARS = ".!?…;。！？؟"
_TRAILING_TRIM = "\"'»”’)]）」』 \t\r\n"


def _strip_tags(text: str) -> str:
    """Remove inline HTML and ASS override tags and trim outer whitespace."""
    if not text:
        return ""
    return _TAG_RE.sub("", text).strip()


def _latin_ratio(text: str) -> float:
    visible = _ASS_ESCAPE_RE.sub(" ", _strip_tags(text))
    cleaned = re.sub(r"[0-9\s\W]", "", visible, flags=re.UNICODE)
    if not cleaned:
        return 0.0
    latin = sum(1 for c in cleaned if "A" <= c <= "Z" or "a" <= c <= "z")
    return latin / len(cleaned)


def _ends_terminal(text: str) -> bool:
    """True if the text ends in sentence-final punctuation (ignoring trailing
    quotes/brackets/whitespace) — i.e. it reads as a complete utterance."""
    t = _strip_tags(text).rstrip(_TRAILING_TRIM)
    return bool(t) and t[-1] in _TERMINAL_CHARS


def _script_issues(original: str, translated: str, target_lang_code: str) -> List[str]:
    """Wrong-writing-system issues for this line (never raises)."""
    try:
        from utils.script_guard import foreign_issues
        return foreign_issues(original, translated, target_lang_code)
    except Exception as e:
        logger.warning(f"Script guard failed (non-critical): {e}")
        return []


def _looks_truncated(original: str, translated: str, target_lang_code: str) -> bool:
    """Detect the 'half-translated long line' symptom.

    When the whole-episode model splits a long cue across two JSON entries and
    renumbers the rest, the original cue keeps only its first clause: a long,
    self-contained source ends up as a target that is far shorter AND stops
    mid-clause. We require all three signals so it stays conservative:

    * the source is long enough that truncation is meaningful (>=60 chars),
    * the source is a complete utterance (ends in terminal punctuation) but the
      target is not (a complete translation almost always mirrors the source's
      terminal punctuation), and
    * the target is far shorter than the source warrants.

    Skipped for compact scripts where char count is not a reliable length proxy.
    """
    profile = get_profile(target_lang_code)
    if profile and profile.compact:
        return False
    orig_visible = _strip_tags(original)
    trans_visible = _strip_tags(translated)
    if len(orig_visible) < 60:
        return False
    if not _ends_terminal(orig_visible) or _ends_terminal(trans_visible):
        return False
    return len(trans_visible) < 0.6 * len(orig_visible)


def validate_lines(
    parsed_srt: List[Dict],
    target_lang_code: str,
    max_tickets: int = 40,
    glossary: Optional[Dict] = None,
) -> List[Dict]:
    """Scan translated lines and return repair tickets.

    Each ticket: ``{"index": global_idx, "issues": [str, ...]}``. Zero LLM cost.

    Covers per-line issues (tags, untranslated-Latin, truncation) and, across the
    whole episode, *alignment drift* — lines whose translation belongs to a
    neighbouring source line. A drift ticket re-translates the line from its own
    source via the repair pass, which corrects the shift regardless of the wrong
    text currently there. ``glossary`` (optional) lets the drift audit use
    verbatim proper nouns as extra anchors alongside digits.
    """
    issues_by_index: Dict[int, List[str]] = {}
    profile = get_profile(target_lang_code)
    check_latin = profile is not None and "LATIN" not in profile.scripts
    is_latin_target = not check_latin and (target_lang_code or "").lower() != "en"

    target_lang_name = "Greek" if target_lang_code.lower() in ("el", "greek") else target_lang_code
    glossary_entries = []
    glossary_index = None
    if glossary and glossary.get("terms"):
        for term_def in glossary.get("terms", []):
            src_term = (term_def.get("term") or "").strip()
            tgt_term = (term_def.get("translation") or "").strip()
            keep_orig = term_def.get("keep_original", False)
            if keep_orig or not src_term or not tgt_term:
                continue
            glossary_entries.append((src_term, tgt_term))
        if glossary_entries:
            from utils.text_normalize import GlossaryTermIndex
            glossary_index = GlossaryTermIndex(
                glossary_entries,
                source_lang="English",
                target_lang=target_lang_name,
                normalization=True,
                stemming=True,
            )

    for i, line in enumerate(parsed_srt):
        original = (line.get("original") or "").strip()
        if not original:
            continue
        translated = (line.get("translations", {}).get(target_lang_code)
                      or line.get("translated") or "").strip()
        if not translated:
            continue  # gaps are handled by the gap-fill/flag logic, not repair

        issues = []

        # Inline tag preservation: same multiset of tags in source and target.
        src_tags = sorted(_TAG_RE.findall(original))
        tgt_tags = sorted(_TAG_RE.findall(translated))
        if src_tags != tgt_tags:
            issues.append("inline formatting tags were changed; copy the source tags verbatim around the translated text")

        # Untranslated detection for non-Latin targets, or multi-word English in Latin targets.
        stripped_original = _strip_tags(original)
        stripped_translated = _strip_tags(translated)
        if check_latin and len(stripped_original.split()) >= 2 and _latin_ratio(translated) > 0.6:
            issues.append("line appears untranslated (mostly Latin characters)")
        elif is_latin_target and is_likely_english(stripped_translated):
            issues.append("line appears untranslated (English text in target language)")

        # Wrong writing system: a stray Hebrew/Arabic/CJK character or a
        # transliteration fragment spliced into a target-language word. The
        # unambiguous visual-twin cases were already repaired for free by the
        # script-guard scrub, so whatever reaches here genuinely needs the source.
        issues.extend(_script_issues(original, translated, target_lang_code))

        # Half-translated long line: a complete source rendered as a short
        # fragment that stops mid-clause (whole-episode split/shift bug).
        if _looks_truncated(original, translated, target_lang_code):
            issues.append(
                "translation appears truncated — it is much shorter than the source and "
                "stops mid-sentence; translate the entire source line in full"
            )

        # Zero-token morphology-aware glossary validation
        if glossary_index is not None:
            matched_indices = glossary_index.match_source(original)
            if matched_indices:
                prepared_tgt = glossary_index.prepare_target(translated)
                for term_idx in matched_indices:
                    if not glossary_index.target_contains(prepared_tgt, term_idx):
                        src_term, tgt_term = glossary_entries[term_idx]
                        issues.append(
                            f"missing glossary term '{src_term}' -> render as '{tgt_term}' "
                            f"(inflect case/article naturally for {target_lang_name} syntax)"
                        )

        if issues:
            issues_by_index.setdefault(i, []).extend(issues)

    # Alignment drift (zero-token, whole-episode): lines whose translation belongs
    # to a neighbour. Merged into the same tickets so they ride the one repair call.
    try:
        from utils.alignment_audit import alignment_tickets, _verbatim_terms
        for t in alignment_tickets(parsed_srt, target_lang_code, _verbatim_terms(glossary)):
            issues_by_index.setdefault(t["index"], []).extend(t["issues"])
    except Exception as e:  # detection must never break the pipeline
        logger.warning(f"Alignment audit failed (non-critical): {e}")

    tickets = [{"index": i, "issues": issues_by_index[i]} for i in sorted(issues_by_index)]
    return tickets[:max_tickets]


def build_repair_prompt_items(items: List[Dict], target_lang_name: str) -> str:
    """One prompt fixing every item in ``items``.

    Each item is ``{"source": str, "current": str, "issues": [str, ...]}``. Item
    numbering starts at 1 and is what the response is mapped back by, so the items
    need no shared origin — the caller may gather them from one episode or from a
    whole project, and either way they cost a single request.
    """
    blocks = []
    for n, item in enumerate(items, start=1):
        blocks.append(
            f"{n}| EN: {item.get('source', '')}\n"
            f"   CURRENT: {item.get('current', '')}\n"
            f"   ISSUES: {'; '.join(item.get('issues') or [])}"
        )
    listing = "\n".join(blocks)
    return (
        f"Fix the following {target_lang_name} subtitle lines. For each numbered item, "
        f"produce a corrected translation that resolves the listed issues while staying "
        f"faithful to the EN source. Preserve any inline tags exactly as in the source.\n\n"
        f"{listing}\n\n"
        f"Output ONLY numbered corrected lines, one per item:\n1| corrected line one\n2| corrected line two"
    )


def build_repair_prompt(
    parsed_srt: List[Dict],
    tickets: List[Dict],
    target_lang_code: str,
    target_lang_name: str,
) -> str:
    """One prompt fixing every ticketed line of an episode."""
    items = []
    for t in tickets:
        line = parsed_srt[t["index"]]
        items.append({
            "source": line.get("original", ""),
            "current": (line.get("translations", {}).get(target_lang_code)
                        or line.get("translated") or ""),
            "issues": t["issues"],
        })
    return build_repair_prompt_items(items, target_lang_name)


async def run_repair_pass(
    parsed_srt: List[Dict],
    tickets: List[Dict],
    target_lang_code: str,
    target_lang_name: str,
    primary_code: str,
    model_name: str,
    rate_limiter,
) -> int:
    """Apply one batched LLM repair call for all tickets. Returns lines fixed.

    Lines the model doesn't return stay flagged for human review.
    """
    if not tickets:
        return 0

    from adk_agents.llm_factory import generate
    from utils.llm_utils import parse_translations_from_text, strip_reasoning_blocks

    prompt = build_repair_prompt(parsed_srt, tickets, target_lang_code, target_lang_name)

    response = await generate(
        model_name=model_name,
        prompt=prompt,
        system_instruction=f"You are a meticulous {target_lang_name} subtitle corrector.",
        temperature=0.2,
        role="repair",
    )
    parsed = parse_translations_from_text(strip_reasoning_blocks(response or ""))

    by_item = {p["index"]: p["text"] for p in parsed}
    fixed = 0
    for n, t in enumerate(tickets, start=1):
        new_text = (by_item.get(n) or "").strip()
        idx = t["index"]
        if new_text:
            parsed_srt[idx].setdefault("translations", {})[target_lang_code] = new_text
            if target_lang_code == primary_code:
                parsed_srt[idx]["translated"] = new_text
            # A returned line still carrying wrong-script characters is not a fix —
            # keep the text (it is usually closer) but leave it flagged for a human
            # rather than reporting a repair that didn't happen.
            residual = _script_issues(parsed_srt[idx].get("original") or "",
                                      new_text, target_lang_code)
            if residual:
                parsed_srt[idx]["needs_review"] = True
                parsed_srt[idx]["review_issues"] = "; ".join(residual)
                continue
            parsed_srt[idx].pop("needs_review", None)
            parsed_srt[idx].pop("review_issues", None)
            fixed += 1
        else:
            parsed_srt[idx]["needs_review"] = True
            parsed_srt[idx]["review_issues"] = "; ".join(t["issues"])
    return fixed
