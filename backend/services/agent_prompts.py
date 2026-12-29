"""
Prompts for the direct runner — one request per chunk of an episode, all context inline.

Every prompt starts with the same block for a show (role, answer format, how to translate, the
show's context guide, the style rules), so the CLIs' prompt caching can reuse it from chunk to
chunk and episode to episode; what changes (story so far, characters, glossary terms, the lines)
comes last. Fix rounds resend only the lines that are missing or wrong, with the reason.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Sequence, Tuple, Union

from services import agent_workspace as aw

_REPLY_LINE = re.compile(r"^\s*(?:[-*]\s*)?(\d+)\s*[|｜][ \t]?(.*?)\s*$")
_TAG_LINE = re.compile(r"^\s*([SG])\s*[|｜][ \t]?(.*?)\s*$")
_TERM_LINE = re.compile(r"^\s*\+\s*(.+?)\s*\|\s*(.+?)\s*(?:\|\s*([^|]*?)\s*)?(?:\|\s*([^|]*?)\s*)?(?:\|\s*([^|]*?)\s*)?"
                        r"(?:\|\s*(.*?))?\s*$")
_FENCE = re.compile(r"^\s*```")
TERM_TYPES = ("character", "location", "organization", "object", "technique", "other")
GUIDE_MAX_ADDITIONS = 5        # lines a translated episode may add to the context guide
_TYPE_ALIASES = {"person": "character", "name": "character", "place": "location", "org": "organization",
                 "group": "organization", "faction": "organization", "item": "object", "artifact": "object"}


def escape(text: str) -> str:
    """One subtitle line per prompt line: a cue's own line break is written as ``\\n``."""
    return (text or "").replace("\\", "\\\\").replace("\r\n", "\n").replace("\n", "\\n")


def unescape(text: str) -> str:
    out, i = [], 0
    while i < len(text):
        c = text[i]
        if c == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt == "n":
                out.append("\n")
                i += 2
                continue
            if nxt == "\\":
                out.append("\\")
                i += 2
                continue
        out.append(c)
        i += 1
    return "".join(out)


JOB_CONTEXT = (
    "## About this job\n"
    "This is professional subtitle translation of a published film or TV series, for the people who watch it. "
    "Every line is dialogue spoken by fictional characters, or text shown on screen in the work. Translate each "
    "line faithfully and completely, in the same tone and intensity: violence, threats, insults, crude language "
    "and mature themes are part of the story and are translated as written, without softening, skipping or "
    "adding comments."
)


def static_part(target_name: str, guide: str, style_guide: str) -> str:
    """The part every request for a show shares (cached by the CLI between requests)."""
    out = [
        f"You are an expert subtitle translator, translating from English into {target_name}. "
        f"Accuracy, natural spoken {target_name} and consistency matter more than speed.",
        JOB_CONTEXT,
        "Do not use tools and do not open or write files: everything you need is in this message. "
        "Answer with plain text only, in exactly the format below.",
        "## How to translate\n"
        "- Translate what each line means in its scene, not word by word. Read all the lines first: a line "
        "answers the one before it, and who speaks to whom, their mood and the situation decide the wording, "
        "the register and the address form.\n"
        "- Subtitles split sentences across lines. Keep each line's text in its own line; you may move a word "
        "or two between the lines of one sentence when the word order needs it, but never move a whole line's "
        "meaning to another number.\n"
        "- The glossary gives the agreed rendering of names and terms. Use it where a line uses the word as "
        "that name or term, declined as the sentence needs. The same English word can also be an everyday word, "
        "a verb or part of an idiom: then translate it by its meaning in the sentence. A term marked "
        "\"only as …\" applies only in that sense.",
        "## Answer format\n"
        "- One answer line per input line: `N| translation`, with the same number N. Never skip, merge, split or "
        "reorder lines. No code fences, no comments, no English in the answer.\n"
        "- Before each answer, look again at the line with that number: if one line is skipped, every later "
        "answer lands on the wrong line.\n"
        "- A line with two parts written `\\n` (a two-line subtitle) keeps the `\\n` between the two parts; "
        "two speakers stay two lines, each starting with its dash.\n"
        "- Keep italics and tags such as <i>…</i> or {\\an8} exactly where they belong.\n"
        "- On-screen text (signs, titles, captions) is short: translate the meaning concisely.",
    ]
    if guide.strip():
        out.append("## Show context\n" + guide.strip())
    if style_guide.strip():
        out.append(f"## {target_name} style rules\n" + style_guide.strip())
    return "\n\n".join(out)


def split_prompt_sections(units: Sequence[aw.Unit]) -> Tuple[List[aw.Unit], List[aw.Unit]]:
    """Split units into ``(dialogue, the rest)`` in the exact order emitted by ``_line_block``: the rest is the
    song lyrics, then the on-screen text."""
    dialogue = [u for u in units if u.kind == "dialogue"]
    others = [u for u in units if u.kind == "lyrics"] + [u for u in units if u.kind not in ("dialogue", "lyrics")]
    return dialogue, others


def _titled_sections(others: Sequence[aw.Unit]) -> List[Tuple[str, List[aw.Unit]]]:
    """The units that are not dialogue, by section, each with the heading it gets in a prompt."""
    lyrics = [u for u in others if u.kind == "lyrics"]
    signs = [u for u in others if u.kind != "lyrics"]
    out = []
    if lyrics:
        out.append((f"# Song lyrics ({len(lyrics)}) — {aw.LYRICS_HINT}", lyrics))
    if signs:
        out.append((f"# On-screen text ({len(signs)}) — signs, titles, captions", signs))
    return out


def _line_block(units: List[aw.Unit], current: Optional[Dict[int, str]] = None,
                problems: Optional[Dict[int, str]] = None) -> List[str]:
    """The lines, with a blank line at scene changes; song lyrics and on-screen text in sections of their own."""
    out: List[str] = []
    dialogue, others = split_prompt_sections(units)
    prev_end = None
    for u in dialogue:
        if prev_end is not None and u.start_ms - prev_end > aw.SCENE_GAP_MS:
            out.append("")
        out.append(f"{u.id}| {escape(u.text)}")
        if problems and u.id in problems:
            if current and (current.get(u.id) or "").strip():
                out.append(f"#   your answer: {escape(current[u.id])}")
            out.append(f"#   problem: {problems[u.id]}")
        prev_end = max(u.end_ms, prev_end or 0)
    for heading, section in _titled_sections(others):
        out += ["", heading]
        for u in section:
            out.append(f"{u.id}| {escape(u.text)}")
            if problems and u.id in problems:
                if current and (current.get(u.id) or "").strip():
                    out.append(f"#   your answer: {escape(current[u.id])}")
                out.append(f"#   problem: {problems[u.id]}")
    return out


def speakers_block(units: List[aw.Unit]) -> str:
    """Who says which lines, from the subtitle file's own speaker names: "12–14 Tanjiro; 15 Nezuko". Kept out of
    the numbered lines so an answer can never carry a name along."""
    spans: List[List] = []   # [first id, last id, speaker]
    for u in units:
        if u.kind != "dialogue" or not u.speaker:
            continue
        if spans and spans[-1][2] == u.speaker and spans[-1][1] == u.id - 1:
            spans[-1][1] = u.id
        else:
            spans.append([u.id, u.id, u.speaker])
    if not spans:
        return ""
    return "; ".join(f"{a}{f'–{b}' if b != a else ''} {who}" for a, b, who in spans)


Neighbours = Dict[int, Tuple[List[Tuple[str, str]], List[Tuple[str, str]]]]
ReviewContext = Sequence[Tuple[int, str, str]]  # chronological (unit_id, source, translation)


def _around_block(units: List[aw.Unit], around: Neighbours) -> List[str]:
    """For lines filled into an already translated episode: the translated lines around each."""
    out: List[str] = []
    for u in units:
        before, after = around.get(u.id, ([], []))
        if not before and not after:
            continue
        out.append(f"Around {u.id}:")
        out += [f"- {escape(s)} → {escape(t)}" for s, t in before]
        out.append(f"- ({u.id}: {escape(u.text)})")
        out += [f"- {escape(s)} → {escape(t)}" for s, t in after]
    return out


def _review_around_block(units: List[aw.Unit], around: Optional[Union[ReviewContext, Neighbours]]) -> List[str]:
    """Merged, deduplicated neighbor lines for a filtered review prompt (no target echoes or duplicate blocks)."""
    if not around:
        return []
    target_ids = {u.id for u in units}
    out: List[str] = []
    if isinstance(around, dict):
        seen_pairs = set()
        for u in units:
            before, after = around.get(u.id, ([], []))
            for s, t in (*before, *after):
                pair = (s, t)
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                out.append(f"- {escape(s)} → {escape(t)}")
        return out
    seen_ids = set()
    prev_uid: Optional[int] = None
    for uid, src, tgt in around:
        if uid in target_ids or uid in seen_ids:
            continue
        seen_ids.add(uid)
        if prev_uid is not None and uid > prev_uid + 1 and not any(prev_uid < tid < uid for tid in target_ids):
            out.append("")
        out.append(f"- {uid}: {escape(src)} → {escape(tgt)}")
        prev_uid = uid
    return out


def translate_prompt(static: str, *, title: str, story: str, characters: str, glossary_lines: List[str],
                     glossary_note: str, earlier: List[Tuple[str, str]], units: List[aw.Unit],
                     want_summary: bool, want_guide: bool, part: str = "",
                     around: Optional[Neighbours] = None, episode_so_far: str = "",
                     want_additions: bool = False) -> str:
    parts = [static, f"## Now translating\n{title}{f' — {part}' if part else ''}"]
    if story.strip():
        parts.append("## Previous episodes\n" + story.strip())
    if episode_so_far.strip():
        parts.append("## This episode so far\n" + episode_so_far.strip())
    if characters.strip():
        parts.append("## Characters\n" + characters.strip())
    if glossary_lines:
        parts.append("## Glossary terms in these lines\n" + glossary_note + "\n" + "\n".join(glossary_lines))
    if earlier:
        parts.append("## Earlier in this episode (already translated, for context only — do not answer these)\n"
                     + "\n".join(f"- {escape(s)} → {escape(t)}" for s, t in earlier))
    context = _around_block(units, around or {})
    if context:
        parts.append("## The episode is already translated except these lines. Around each of them (for context "
                     "only — do not answer these; match their wording, names and address forms)\n" + "\n".join(context))
    speakers = speakers_block(units)
    if speakers:
        parts.append("## Who speaks (the subtitle file's own names; lines not listed are not named)\n" + speakers)
    parts.append("\n".join([f"## Lines to translate ({len(units)})", *_line_block(units)]))
    extra = []
    if want_summary and part:
        extra.append("- After the last line, sum up what has happened in this episode so far (the earlier parts "
                     "too) in 2–4 plain sentences, each on its own line starting with `S| `.")
    elif want_summary:
        extra.append("- After the last line, add 2–3 plain sentences about what happens in this episode, each on "
                     "its own line starting with `S| `.")
    if want_guide:
        extra.append("- The show has no context guide yet: after that, add 3–6 lines about the show (premise, "
                     "setting, tone, how the characters address each other), each starting with `G| `.")
    if want_additions:
        extra.append(f"- The show context above is the guide so far. If this episode brought something new that "
                     f"later episodes need (a new recurring character, a changed relationship, a new place), add at "
                     f"most {GUIDE_MAX_ADDITIONS} short lines, one fact each, each starting with `G| `. Leave out "
                     f"anything the guide already says, and add none when nothing is new.")
    extra.append("- At the very end you may list recurring names or terms that are NOT in the glossary, one per line: "
                 f"`+ term | translation | type | gender | used as` (type: {', '.join(TERM_TYPES)}; gender of the "
                 "person or noun; \"used as\" only for a word that also has an everyday meaning). Only names and fixed "
                 "terms — never everyday words, and never a rendering that only fits one scene (a nickname, an insult).")
    parts.append("## After the lines\n" + "\n".join(extra))
    return "\n\n".join(parts) + "\n"


def fix_prompt(static: str, *, title: str, glossary_lines: List[str], glossary_note: str, units: List[aw.Unit],
               current: Dict[int, str], problems: Dict[int, str], around: Optional[Neighbours] = None) -> str:
    parts = [static, f"## Now translating\n{title}"]
    if glossary_lines:
        parts.append("## Glossary terms in these lines\n" + glossary_note + "\n" + "\n".join(glossary_lines))
    context = _around_block(units, around or {})
    if context:
        parts.append("## Around these lines (already translated, for context only — do not answer these)\n"
                     + "\n".join(context))
    speakers = speakers_block(units)
    if speakers:
        parts.append("## Who speaks (the subtitle file's own names)\n" + speakers)
    parts.append("\n".join(["## Lines to fix",
                            "Your previous answer left these lines missing or wrong. Answer with the corrected lines "
                            "only, in the same format.", *_line_block(units, current, problems)]))
    return "\n\n".join(parts) + "\n"



REVIEW_MARK = "## The translation to check"
_REVIEW_LINE = re.compile(r"^\s*(?:[-*]\s*)?(\d+)\s*(\?)?\s*[|｜][ \t]?(.*?)\s*$")


def review_prompt(static: str, *, title: str, part: str = "", glossary_lines: List[str], glossary_note: str,
                  characters: str, units: List[aw.Unit], current: Dict[int, str],
                  around: Optional[Union[ReviewContext, Neighbours]] = None) -> str:
    """The second pass: the same shared part (so the CLI's cache serves it), then the English lines with their
    translations, and what to correct. The answer lists only the lines that change (``N|``) or that a person
    should look at (``N?|``), each with the problem after ``##``."""
    parts = [static, f"## Now reviewing\n{title}{f' — {part}' if part else ''}"]
    if characters.strip():
        parts.append("## Characters\n" + characters.strip())
    if glossary_lines:
        parts.append("## Glossary terms in these lines\n" + glossary_note + "\n" + "\n".join(glossary_lines))
    context = _review_around_block(units, around)
    if context:
        parts.append("## Around these lines (already translated, for context only — do not review or answer these)\n"
                     + "\n".join(context))
    speakers = speakers_block(units)
    if speakers:
        parts.append("## Who speaks (the subtitle file's own names)\n" + speakers)
    rows: List[str] = []
    dialogue, others = split_prompt_sections(units)
    prev_end = None
    for u in dialogue:
        if prev_end is not None and u.start_ms - prev_end > aw.SCENE_GAP_MS:
            rows.append("")
        rows += [f"{u.id}", f"   EN: {escape(u.text)}", f"   TR: {escape(current.get(u.id, ''))}"]
        prev_end = max(u.end_ms, prev_end or 0)
    for heading, section in _titled_sections(others):
        if rows:
            rows.append("")
        rows.append(heading)
        for u in section:
            rows += [f"{u.id}", f"   EN: {escape(u.text)}", f"   TR: {escape(current.get(u.id, ''))}"]
    parts.append(f"{REVIEW_MARK} ({len(units)} lines: number, English, translation; on-screen text last)\n"
                 + "\n".join(rows))
    parts.append(
        "## Your task now\n"
        "You are the reviewer of this translation, not its translator. The answer format above does not apply to "
        "this request: use the one below. Check every translation against its English line and the lines around it, "
        "and correct only real errors:\n"
        "- meaning: something wrong, missing or added; a wrong negation, number, tense or person; an idiom or joke "
        "translated word for word;\n"
        "- agreement: the gender and number of the speaker and of the person spoken to (adjectives, participles); "
        "the same form of address (familiar or formal, singular or plural) between the same people;\n"
        "- names and terms: the glossary renderings, declined as the sentence needs; a name left in English;\n"
        "- placement: a translation that belongs to the line before or after, or answers the wrong line.\n"
        "Do not touch a line for style, synonyms or punctuation when it is correct and natural; keep tags and "
        "`\\n` line breaks as they are.\n\n"
        "## Answer format\n"
        "- A line you correct: `N| the corrected translation ## the problem in a few words`.\n"
        "- A line that seems wrong but that you cannot correct with confidence: `N?| your best suggestion ## the "
        "problem`.\n"
        "- Leave out every line that is right. If all of them are right, answer only `OK`.")
    return "\n\n".join(parts) + "\n"


_REVIEW_REASON_SPLIT = re.compile(r"\s*##\s*")


def parse_review(
    text: str,
    allowed: set,
    sources: Optional[Dict[int, str]] = None,
) -> Dict[str, Dict[int, Tuple[str, str]]]:
    """``{"fixes": {N: (translation, problem)}, "flags": {N: (suggestion, problem)}}`` from a review reply."""
    fixes: Dict[int, Tuple[str, str]] = {}
    flags: Dict[int, Tuple[str, str]] = {}
    for raw in (text or "").splitlines():
        m = _REVIEW_LINE.match(raw)
        if not m:
            continue
        uid = int(m.group(1))
        if uid not in allowed:
            continue
        body = m.group(3)
        reason = ""
        src_text = (sources or {}).get(uid, "") or ""
        if "##" not in src_text:
            if "##" in body:
                parts = _REVIEW_REASON_SPLIT.split(body, maxsplit=1)
                body = parts[0]
                reason = parts[1] if len(parts) > 1 else ""
        else:
            if " ## " in body and body.count("##") > src_text.count("##"):
                body, reason = body.rsplit(" ## ", 1)
            elif body.rstrip().endswith("##") and body.count("##") > src_text.count("##"):
                body = body.rstrip()[:-2]
        body = unescape(body).strip()
        if not body:
            continue
        (flags if m.group(2) else fixes)[uid] = (body, reason.strip())
    return {"fixes": fixes, "flags": flags}

def line_prompt(static: str, *, title: str, text: str, before: List[Tuple[str, str]], after: List[Tuple[str, str]],
                characters: str, glossary_lines: List[str], glossary_note: str, current: str = "") -> str:
    """One line translated again (the editor's "retranslate this line"): the lines around it with the
    translations they have, so the answer fits the scene, plus the show's glossary hits and characters."""
    parts = [static, f"## Now translating\n{title}"]
    if characters.strip():
        parts.append("## Characters\n" + characters.strip())
    if glossary_lines:
        parts.append("## Glossary terms in this line\n" + glossary_note + "\n" + "\n".join(glossary_lines))

    def pair(src: str, tgt: str) -> str:
        return f"- {escape(src)} → {escape(tgt)}" if tgt else f"- {escape(src)}"

    if before or after:
        parts.append("## The lines around it (for context only — do not answer these; match their wording, names "
                     "and address forms)\n" + "\n".join([*(pair(s, t) for s, t in before), "- (the line you translate goes here)",
                                                         *(pair(s, t) for s, t in after)]))
    parts.append(f"## Line to translate (1)\n1| {escape(text)}")
    if current.strip():
        parts.append("## The current translation\n"
                     f"{escape(current)}\n"
                     "A person asked for another attempt: write a fresh translation of the line. Repeat the current "
                     "one only if it is clearly the only correct rendering.")
    parts.append("## After the line\nAnswer with exactly one line, `1| translation`, and nothing else.")
    return "\n\n".join(parts) + "\n"


def context_prompt(*, show: str, target_name: str, brief: Dict, lines: List[str], want_guide: bool, want_terms: bool,
                   guide: str = "", known_terms: Optional[List[str]] = None, episodes: int = 0) -> str:
    """The brief a translator reads before a show: a context guide (``G|`` lines) and/or glossary entries
    (``+ term | …`` lines), built from what Sonarr/Radarr know of the show, a spread of its dialogue and the
    model's own knowledge of it. ``guide``: the current guide, to be improved rather than started again."""
    kind = ("anime film" if brief.get("anime") else "film") if brief.get("movie") else \
        ("anime series" if brief.get("anime") else "TV series")
    facts = [f"Title: {show}" + (f" ({brief['year']})" if brief.get("year") else ""), f"Kind: {kind}"]
    if brief.get("original_language"):
        facts.append(f"Original language: {brief['original_language']}")
    if brief.get("genres"):
        facts.append("Genres: " + ", ".join(str(g) for g in brief["genres"]))
    if brief.get("overview"):
        facts.append("Overview: " + str(brief["overview"]).strip())
    parts = [
        f"You are preparing the translation brief for {'an' if kind[0] in 'aeiou' else 'a'} {kind} whose English subtitles will be translated into "
        f"{target_name}. A translator reads this brief before every episode, so it must be accurate, short and "
        f"practical.",
        JOB_CONTEXT,
        "Do not use tools and do not open or write files: everything you need is in this message. Answer with plain "
        "text only, in exactly the format below.",
        "## The work\n" + "\n".join(facts),
    ]
    if lines:
        where = f" from the first {episodes} episodes" if episodes > 1 else ""
        parts.append(f"## Dialogue sample ({len(lines)} lines{where}; context only — do not translate them)\n"
                     + "\n".join(escape(t) for t in lines))
    else:
        parts.append("## Dialogue sample\nNo dialogue is available yet: work from the facts above and what you know "
                     "of the work. Leave out anything you are not sure of.")
    if guide.strip():
        parts.append("## The current context guide (keep what is right, fix what is wrong, add what is missing)\n"
                     + guide.strip())
    todo = []
    if want_guide:
        todo.append(
            "### Context guide\n"
            "Write 12–25 lines in English, each starting with `G| `, as instructions to the translator: the setting and "
            "premise in two or three lines; the tone; how the main characters relate to each other and address each "
            f"other (formal or familiar, the singular or plural “you” in {target_name}); the register and how strong "
            f"the language is, and how to render it in {target_name}; how to handle honorifics, titles, forms of "
            f"address and names; recurring jokes or fixed phrases. Do not list name renderings here — the glossary "
            f"does that.")
    if want_terms:
        known = f" Already in the glossary (do not repeat): {', '.join(known_terms[:150])}." if known_terms else ""
        todo.append(
            "### Glossary\n"
            f"List up to 60 recurring names and fixed terms, one per line: `+ term | {target_name} rendering | type | "
            f"gender | used as | note`. Type is one of {', '.join(TERM_TYPES)}. For a character give the gender "
            f"(masculine, feminine, neuter, or unknown) — {target_name} agreement depends on it. Leave `used as` "
            "empty unless the word is also an everyday word (then say in which sense it is the term). `note`: at most "
            "twelve words on who or what it is. Only character names, places, organisations, invented or fixed terms "
            f"— never everyday words. Use the established {target_name} rendering when the work has one, otherwise "
            f"transliterate.{known}")
    parts.append("## What to write\n" + "\n\n".join(todo) + "\n\nAnswer with only the `G|` and `+` lines.")
    return "\n\n".join(parts) + "\n"


NO_TOOLS = ("Do not use tools and do not open or write files: everything you need is in this message. Answer with "
            "plain text only, in exactly the format below.")


def summary_prompt(show: str, episode: str, lines: List[str]) -> str:
    """A short summary of one episode from a spread of its lines, as `S|` lines."""
    return "\n\n".join([
        "You summarise episodes of a film or TV series for the translator who works on the next one.",
        JOB_CONTEXT, NO_TOOLS,
        f"## Episode\n{show} — {episode}",
        f"## Subtitle text (a spread of {len(lines)} lines; context only)\n" + "\n".join(escape(t) for t in lines),
        "## What to write\nSum up what happens in this episode in 2–3 plain sentences (at most 50 words): the key "
        "events, what changes for the characters, new recurring names. Do not quote dialogue. Write it in the "
        "language of the subtitle text above, each sentence on its own line starting with `S| `. Answer with only "
        "those lines."]) + "\n"


def harvest_prompt(target_name: str, pairs: List[Tuple[str, str]], known: List[str]) -> str:
    """New glossary terms found in translated lines (English → target), as `+ term | …` lines."""
    sample = "\n".join(f"{i}| {escape(s)}  →  {escape(t)}" for i, (s, t) in enumerate(pairs, 1))
    return "\n\n".join([
        f"You are a terminology analyst for subtitles translated from English into {target_name}.",
        JOB_CONTEXT, NO_TOOLS,
        f"## Translated lines ({len(pairs)})\n{sample}",
        "## What to write\nList the recurring character names, places, organisations, objects and invented terms in "
        "these lines that a glossary should fix, one per line: `+ term | rendering | type | gender | used as | "
        f"note`. The rendering is the {target_name} form the translation uses (or should use). Type is one of "
        f"{', '.join(TERM_TYPES)}; gender is masculine, feminine, neuter or unknown (for characters it matters in "
        f"{target_name}); leave `used as` empty unless the word also has an everyday meaning; `note`: at most twelve "
        "words. Never list everyday words."
        + (f" Already in the glossary (do not repeat): {', '.join(known[:150])}." if known else "")
        + " Answer with only the `+` lines."]) + "\n"


def repair_prompt(body: str) -> str:
    """``body`` (the numbered correction request of ``utils.qc_funnel``) with the job framing the CLI needs."""
    return "\n\n".join([JOB_CONTEXT, NO_TOOLS, body]) + "\n"


_CHATTER_LINE = re.compile(
    r"^\s*(?:"
    r"(?:all\s+)?done[.!?]*"
    r"|(?:finished|complete|completed)[.!?]*"
    r"|that(?:'s|\s+is)\s+(?:all|everything|it)[.!?]*"
    r"|hope\s+this\s+helps[.!?]*"
    r"|thanks?(?:\s+for\s+\w+)*[.!?]*"
    r"|thank\s+you(?:\s+for\s+\w+)*[.!?]*"
    r"|let\s+me\s+know\s+if\b.*"
    r"|(?:translation|translations|lines?)\s+(?:complete|completed|finished|done)[.!?]*"
    r"|here\s+(?:is|are)\s+the\s+(?:translation|translations|corrected|fixed)\b.*"
    r"|note\s*:.*"
    r")\s*$",
    re.I,
)


def parse_reply(
    text: str,
    allowed: Optional[set] = None,
    two_line: Optional[set] = None,
    line_counts: Optional[Dict[int, int]] = None,
) -> Dict:
    """``N| text`` answers, ``S|`` summary lines, ``G|`` context-guide lines and ``+ term | rendering | type |
    gender | used as | note`` lines (everything after the rendering optional) from a reply. Chatter, code
    fences and numbers outside ``allowed`` are ignored (and counted). Multi-line cues (``line_counts`` or
    ``two_line``) answered across unprefixed lines keep only up to their expected line count and reject
    trailing English meta-chatter."""
    answers: Dict[int, str] = {}
    summary: List[str] = []
    guide: List[str] = []
    terms: List[Dict] = []
    extra = 0
    last: Optional[int] = None  # the answer the previous line belonged to

    def _expected_lines(uid: int) -> int:
        if line_counts and uid in line_counts:
            return max(1, int(line_counts[uid]))
        if two_line and uid in two_line:
            return 2
        return 1

    for raw in (text or "").splitlines():
        line = raw.rstrip()
        if not line.strip() or _FENCE.match(line):
            last = None
            continue
        m = _REPLY_LINE.match(line)
        if m:
            n = int(m.group(1))
            last = None
            if allowed is not None and n not in allowed:
                extra += 1
                continue
            answers[n] = unescape(m.group(2)).strip()
            last = n if (answers[n].count("\n") + 1) < _expected_lines(n) else None
            continue
        if (last is not None and (answers[last].count("\n") + 1) < _expected_lines(last)
                and not line.lstrip().startswith(("#", "+")) and not _TAG_LINE.match(line)
                and not _CHATTER_LINE.match(line)):
            answers[last] = f"{answers[last]}\n{unescape(line.strip())}"
            if (answers[last].count("\n") + 1) >= _expected_lines(last):
                last = None
            continue
        last = None
        t = _TAG_LINE.match(line)
        if t:
            (summary if t.group(1) == "S" else guide).append(t.group(2).strip())
            continue
        tm = _TERM_LINE.match(line)
        if tm:
            fields = dict(zip(("term", "translation", "type", "gender", "sense", "notes"), tm.groups()))
            entry = {k: v.strip() for k, v in fields.items() if v and v.strip()}
            if entry.get("term") and entry.get("translation"):
                if entry.get("type"):
                    kind = entry["type"].lower()
                    entry["type"] = kind if kind in TERM_TYPES else _TYPE_ALIASES.get(kind, "other")
                terms.append(entry)
    return {"answers": answers, "summary": " ".join(s for s in summary if s), "guide": "\n".join(g for g in guide if g),
            "terms": terms, "extra": extra}
