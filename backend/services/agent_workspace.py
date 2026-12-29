"""
Agent translation workspace — the file contract between Omnisub and an external AI
agent (Claude Code, Antigravity, ...) that stands in for the translation model.

Omnisub does everything except the translating:

* prepare — pick the cues that still need a translation, drop karaoke/drawings,
  collapse repeats (a sign redrawn on every frame, stacked typesetting layers) into
  one *unit*, and write a work file the agent can read top to bottom.
* agent   — replaces the English after each ``N|`` with the target language.
* submit  — parse and validate the work file, then fan each unit's translation back
  out to every cue it stands for. Post-processing (Script Guard, TM, glossary,
  export) is the caller's job.

This module is pure logic over cue lists and strings — no queue, no disk layout —
so it is cheap to test and the same rules apply however the work file arrives.
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field, asdict
from typing import Dict, List, Optional, Tuple

from utils.ass_parser import (
    refresh_passthrough,
    is_untranslatable_text,
    _srt_timecode_to_ms,
    _SONG_STYLE_RE,
    apply_song_lyrics_memory,
)
from utils.language_profiles import get_profile, is_likely_english, script_regex_for

# Raised whenever ``build_units`` groups or numbers units differently: a workspace planned by an older version is
# released and planned again instead of being read with the wrong numbers. 3: song lyrics are units of their own.
PLAN_VERSION = 3
WORK_FILE = "translation.txt"
PLAN_FILE = "plan.json"
BRIEF_FILE = "BRIEF.md"
TERMS_FILE = "new_terms.json"
SUMMARY_FILE = "episode_summary.txt"
GUIDE_FILE = "context_guide.md"

# Gap (ms) between two dialogue units that starts a new scene paragraph in the work file.
SCENE_GAP_MS = 4000

_LATIN_WORD = re.compile(r"[A-Za-z]{2,}")
_WORD_CHARS = re.compile(r"[^\W\d_]+", re.UNICODE)
_ENGLISH_ONLY_SINGLE_WORDS = frozenset({
    "hello", "goodbye", "bye", "thanks", "please", "sorry", "yes", "yeah",
    "yep", "nope", "maybe", "really", "actually", "anyway", "whatever",
    "welcome", "wait", "listen", "look", "come", "here", "there", "what",
    "why", "how", "who", "when", "where",
})
_NUMBERED = re.compile(r"^\s*(\d+)\s*[|｜]\s?(.*)$")
_FENCE = re.compile(r"^\s*```")


@dataclass
class Unit:
    """One distinct thing to translate, standing for one or more cues."""
    id: int
    kind: str                       # "dialogue" | "lyrics" | "sign"
    text: str                       # source text (may contain newlines)
    cues: List[int] = field(default_factory=list)
    start_ms: int = 0
    end_ms: int = 0
    speaker: str = ""               # an ASS event's Name (actor) field, when it names a character


# ASS "Name" values that label a kind of line rather than a speaker.
_NOT_SPEAKERS = {"sign", "signs", "ts", "typeset", "typesetting", "title", "titles", "op", "ed", "insert", "song",
                 "songs", "lyrics", "karaoke", "kfx", "tl", "tlc", "tl note", "tn", "note", "notes", "credit",
                 "credits", "staff", "default", "main", "top", "italics", "flashback", "eyecatch", "next episode",
                 "preview", "logo", "text", "caption", "captions", "sfx", "fx", "music", "bgm", "on screen", "narrator",
                 "unknown", "none", "n/a"}


def speaker_of(meta: Optional[Dict]) -> str:
    """The character an ASS event's Name field names ("" for none, or for labels such as "Signs" or "OP")."""
    name = " ".join(str((meta or {}).get("name") or "").split())
    if not name or len(name) > 40 or name.lower() in _NOT_SPEAKERS or not any(c.isalpha() for c in name):
        return ""
    return name


def layer_key(slots: Dict[tuple, List[str]], base: tuple, speaker: str) -> tuple:
    """The dedup key of a spoken line at ``base`` (its times and text). Stacked typesetting layers are one line,
    but two *named* speakers saying the same thing at the same moment are two: the translation may differ with
    their gender. A layer that names nobody belongs with one that does. ``slots``: this episode's lines so far."""
    who = " ".join((speaker or "").split()).casefold()
    known = slots.setdefault(base, [])
    for i, name in enumerate(known):
        if not who or not name or name == who:
            known[i] = name or who
            return (*base, i)
    known.append(who)
    return (*base, len(known) - 1)


# Order of the kinds in the work file and the prompts.
_KIND_ORDER = {"dialogue": 0, "lyrics": 1, "sign": 2}


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _has_letters(text: str) -> bool:
    return any(ch.isalpha() for ch in text or "")


def cue_translation(cue: Dict, target_code: str, is_primary: bool = True) -> str:
    """The cue's current translation into ``target_code`` ('' if none)."""
    text = (cue.get("translations") or {}).get(target_code) or ""
    if not text and is_primary:
        text = cue.get("translated") or ""
    return text.strip()


def looks_misaligned(source: str, translation: str) -> bool:
    """A translation that cannot belong to this source line: several times longer, or a
    multi-line block for a one-line source. Old by-index imports pasted a whole info
    card into one cue's translation; such text overflows its slot and is wrong anyway."""
    s, t = (source or "").strip(), (translation or "").strip()
    if not s or not t:
        return False
    if len(t) > 3.0 * len(s) + 40:
        return True
    breaks = len(re.findall(r"\\[Nn]|\n", t))
    return breaks >= 2 and "\n" not in s and len(t) > 2.2 * len(s) + 20


def looks_untranslated(source: str, translation: str, target_code: str) -> bool:
    """True when ``translation`` is missing or is still the source language.

    For a target written in its own script (Greek, Cyrillic, CJK, ...) a line with
    Latin words and not a single target-script character was not translated. For
    Latin-script targets, single-word cognates/proper nouns ("No.", "OK.", "Doctor")
    are allowed while multi-word copies or English sentences are caught.
    """
    t = (translation or "").strip()
    if not t:
        return True
    profile = get_profile(target_code)
    is_latin_target = profile is None or "LATIN" in profile.scripts
    if _norm(t).casefold() == _norm(source).casefold():
        if is_latin_target:
            words = _WORD_CHARS.findall(_norm(t))
            if len(words) <= 1:
                if len(words) == 1 and (target_code or "").lower() != "en" and words[0].lower() in _ENGLISH_ONLY_SINGLE_WORDS:
                    return True
                return False
        return _has_letters(source)
    if looks_misaligned(source, t):
        return True
    script = script_regex_for(target_code)
    if script is None:
        return (target_code or "").lower() != "en" and is_likely_english(t)
    if script.search(t):
        return False
    return bool(_LATIN_WORD.search(t))


def _cue_times(cue: Dict) -> Tuple[int, int]:
    meta = cue.get("_ass") if isinstance(cue.get("_ass"), dict) else None
    if meta and meta.get("start_ms") is not None:
        return int(meta.get("start_ms") or 0), int(meta.get("end_ms") or 0)
    tc = cue.get("timecode") or f"{cue.get('start', '')} --> {cue.get('end', '')}"
    return _srt_timecode_to_ms(tc)


def build_units(
    cues: List[Dict],
    target_code: str,
    is_primary: bool = True,
    full: bool = False,
    project_meta: Optional[Dict] = None,
    translate_lyrics: Optional[bool] = None,
) -> Tuple[List[Unit], Dict[str, int]]:
    """Group an episode's cues into the units an agent has to translate.

    * Karaoke, vector drawings, blank cues and cues without a single letter ("♪", "...")
      are skipped — they export as authored.
    * When ``translate_lyrics`` is False, song lyrics (OP/ED/insert songs) are also skipped.
      When True (default), readable song lyrics are included for translation.
    * Signs and song lyrics are merged by text across the whole episode; dialogue only merges
      exact layer duplicates (same text, same timing, no two different speakers).
    * ``full=False`` keeps only units whose cues lack a real translation; a lyric unit then
      stands for just the cues that lack one.
    """
    refresh_passthrough(cues)

    if translate_lyrics is None:
        if project_meta:
            translate_lyrics = project_meta.get("settings", {}).get(
                "translate_lyrics", project_meta.get("translate_lyrics", True)
            )
        else:
            translate_lyrics = True

    groups: Dict[tuple, Unit] = {}
    order: List[tuple] = []
    speaker_slots: Dict[tuple, List[str]] = {}
    passthrough = 0
    for i, cue in enumerate(cues):
        meta = cue.get("_ass") if isinstance(cue.get("_ass"), dict) else {}
        text = (cue.get("original") or "").strip()
        is_song = (
            bool(_SONG_STYLE_RE.search(meta.get("style") or ""))
            or meta.get("kind") == "lyrics"
            or meta.get("reason") == "lyrics"
        )

        if is_song and translate_lyrics:
            if (
                meta.get("kind") in ("karaoke", "drawing")
                or not text
                or not _has_letters(text)
                or is_untranslatable_text(text, kind=meta.get("kind"))
            ):
                passthrough += 1
                continue
        else:
            if (
                meta.get("translatable") is False
                or not text
                or not _has_letters(text)
                or is_untranslatable_text(text, kind=meta.get("kind"))
                or is_song
            ):
                passthrough += 1
                continue

        kind = "sign" if meta.get("kind") == "sign" else "lyrics" if is_song else "dialogue"
        start, end = _cue_times(cue)
        speaker = speaker_of(meta) if kind == "dialogue" else ""
        if kind != "dialogue":
            key = (kind, _norm(text).casefold())
        elif meta:
            key = layer_key(speaker_slots, ("dialogue", start, end, _norm(text)), speaker)
        else:
            key = ("cue", i)
        unit = groups.get(key)
        if unit is None:
            unit = groups[key] = Unit(id=0, kind=kind, text=text, start_ms=start, end_ms=end, speaker=speaker)
            order.append(key)
        elif not unit.speaker:
            unit.speaker = speaker
        unit.cues.append(i)

    all_units = [groups[k] for k in order]
    needed = []
    for u in all_units:
        if u.kind == "lyrics" and not full:
            u.cues = [c for c in u.cues
                      if looks_untranslated(u.text, cue_translation(cues[c], target_code, is_primary), target_code)]
            if u.cues:
                needed.append(u)
            continue
        existing = next((t for t in (cue_translation(cues[c], target_code, is_primary) for c in u.cues) if t), "")
        if full or looks_untranslated(u.text, existing, target_code):
            needed.append(u)

    needed.sort(key=lambda u: (_KIND_ORDER[u.kind], u.start_ms))
    for n, u in enumerate(needed, start=1):
        u.id = n

    stats = {
        "total_cues": len(cues),
        "passthrough_cues": passthrough,
        "distinct_units": len(all_units),
        "units": len(needed),
        "dialogue_units": sum(1 for u in needed if u.kind == "dialogue"),
        "lyric_units": sum(1 for u in needed if u.kind == "lyrics"),
        "sign_units": sum(1 for u in needed if u.kind == "sign"),
        "already_translated_units": len(all_units) - len(needed),
    }
    return needed, stats


def build_workspace(
    cues: List[Dict],
    project_meta: Dict,
    target_code: str = "el",
    is_primary: bool = True,
    full: bool = False,
) -> Tuple[List[Unit], Dict[str, int]]:
    """Pre-fills recurring lyrics from memory, then groups cues into translation units."""
    apply_song_lyrics_memory(cues, project_meta, target_code, is_primary=is_primary)
    return build_units(cues, target_code, is_primary=is_primary, full=full, project_meta=project_meta)



def translation_gaps(stats: Dict[str, int]) -> Dict[str, int]:
    """What is still untranslated, from ``build_units`` stats, in the shape stored on an episode
    (``translation_gaps``): sung lines count with the spoken ones."""
    return {"dialogue": stats["dialogue_units"] + stats["lyric_units"], "signs": stats["sign_units"],
            "total_lines": stats["distinct_units"]}


CHANGED_FINGERPRINT = "changed"   # never a sha1 hex digest, so it compares unequal to every stored fingerprint


def source_fingerprint(cues: List[Dict], units: List[Unit]) -> str:
    """Hash of the cue sources the units point at — detects a re-imported episode.

    Units address cues by position. A cue list that got shorter since the plan was made (a re-import,
    the lazy ASS compaction, an editor deletion) is a changed episode too, so an index past the end
    yields ``CHANGED_FINGERPRINT`` instead of raising: the caller then rejects the stale plan."""
    h = hashlib.sha1()
    n = len(cues)
    for u in units:
        for c in u.cues:
            if not isinstance(c, int) or c < 0 or c >= n:
                return CHANGED_FINGERPRINT
            h.update(f"{c}\x1f{(cues[c].get('original') or '').strip()}\x1e".encode("utf-8"))
    return h.hexdigest()


def plan_matches(cues: List[Dict], plan: Dict) -> bool:
    """Whether ``plan`` (a workspace's plan.json) still describes ``cues`` (the episode as stored now)."""
    try:
        if not cues:
            return False
        return source_fingerprint(cues, units_from_plan(plan)) == plan.get("source_fingerprint")
    except Exception:
        return False


def units_to_plan(units: List[Unit], fingerprint: str, stats: Dict[str, int], mode: str) -> Dict:
    return {
        "version": PLAN_VERSION,
        "plan_version": PLAN_VERSION,
        "mode": mode,
        "source_fingerprint": fingerprint,
        "stats": stats,
        "units": [asdict(u) for u in units],
    }


def plan_is_current_version(plan: Dict) -> bool:
    """Whether the plan's units are numbered the way this version numbers them."""
    return isinstance(plan, dict) and plan.get("plan_version", plan.get("version")) == PLAN_VERSION


def units_from_plan(plan: Dict) -> List[Unit]:
    return [Unit(**u) for u in plan.get("units", [])]


LYRICS_HINT = "sung lines: concise and poetic, each one short enough to read while it is sung"


def render_work_file(units: List[Unit], title: str, target_language: str) -> str:
    """The file the agent edits: one ``N| text`` entry per unit, English to replace."""
    dialogue = [u for u in units if u.kind == "dialogue"]
    lyrics = [u for u in units if u.kind == "lyrics"]
    signs = [u for u in units if u.kind == "sign"]
    lines = [
        f"# {title}",
        f"# Replace the English after each \"N|\" with {target_language}. Keep every number exactly once.",
        "# A cue may continue on the next line without a number. Lines starting with # are ignored.",
        "",
    ]

    def entry(u: Unit) -> None:
        first, *rest = u.text.splitlines() or [""]
        lines.append(f"{u.id}| {first.strip()}")
        lines.extend(r.strip() for r in rest if r.strip())

    if dialogue:
        lines.append(f"# ===== DIALOGUE ({len(dialogue)}) — blank lines mark scene changes =====")
        prev_end = None
        for u in dialogue:
            if prev_end is not None and u.start_ms - prev_end > SCENE_GAP_MS:
                lines.append("")
            entry(u)
            prev_end = max(u.end_ms, prev_end or 0)
        lines.append("")
    if lyrics:
        lines.append(f"# ===== SONG LYRICS ({len(lyrics)}) — {LYRICS_HINT} =====")
        for u in lyrics:
            entry(u)
        lines.append("")
    if signs:
        lines.append(f"# ===== ON-SCREEN TEXT ({len(signs)}) — signs, titles, info cards; keep them short =====")
        for u in signs:
            entry(u)
        lines.append("")
    return "\n".join(lines)


def parse_work_file(content: str) -> Tuple[Dict[int, str], Dict[str, List]]:
    """Read ``N| text`` entries (with continuation lines) from a work file.

    Returns ``({id: text}, issues)`` where issues lists duplicate ids and text that
    belongs to no entry.
    """
    entries: Dict[int, List[str]] = {}
    duplicates: List[int] = []
    stray: List[str] = []
    current: Optional[int] = None
    for raw in (content or "").lstrip("﻿").splitlines():
        line = raw.rstrip()
        if not line.strip():
            current = None
            continue
        m = _NUMBERED.match(line)
        if m:
            n = int(m.group(1))
            if n in entries:
                duplicates.append(n)
            text = m.group(2).strip()
            entries[n] = [text] if text else []
            current = n
            continue
        if line.lstrip().startswith("#") or _FENCE.match(line):
            continue
        if current is not None:
            entries[current].append(line.strip())
        else:
            stray.append(line.strip())
    parsed = {n: "\n".join(parts).strip() for n, parts in entries.items()}
    return parsed, {"duplicates": duplicates, "stray": stray[:10]}


def validate(
    units: List[Unit],
    translations: Dict[int, str],
    target_code: str,
    glossary: Optional[Dict] = None,
    target_language: str = "Greek",
    vocab: Optional[set] = None,
) -> Dict:
    """Check a parsed work file before anything is written.

    Blocking: a unit with no text, or more lines still in the source language than
    the 1% allowance (a stray acronym is tolerable, a copied scene is not).
    Advisory: glossary terms whose rendering is not found in the line (terms that are
    also everyday words are left to the translator's judgment), and dialogue lines whose
    translation seems to belong to another line (``misplaced``).
    """
    missing = [u.id for u in units if not (translations.get(u.id) or "").strip()]
    untranslated = [
        u.id for u in units
        if (translations.get(u.id) or "").strip() and looks_untranslated(u.text, translations[u.id], target_code)
    ]
    known = {u.id for u in units}
    unknown = sorted(n for n in translations if n not in known)
    allowance = math.floor(len(units) * 0.01)

    glossary_warnings: List[Dict] = []
    if glossary and glossary.get("terms"):
        try:
            # Agents are told to decline glossary terms, so a declined form ("του
            # Τείχους Μαρία") counts as a match (contains_term with stemming).
            from utils.glossary_judgment import Matcher, missing_terms
            matcher = Matcher(glossary["terms"], vocab)
            for u in units:
                out = translations.get(u.id) or ""
                if not out.strip():
                    continue
                for t in missing_terms(u.text, out, matcher, target_language):
                    glossary_warnings.append({"id": u.id, "term": t["term"], "expected": t["translation"]})
                if len(glossary_warnings) >= 25:
                    break
        except Exception:
            pass

    return {
        "total": len(units),
        "translated": len(units) - len(missing) - len(untranslated),
        "missing": missing,
        "untranslated": untranslated,
        "unknown_ids": unknown[:20],
        "untranslated_allowance": allowance,
        "glossary_warnings": glossary_warnings,
        "misplaced": misplaced_lines(units, translations, target_code),
        "ok": not missing and len(untranslated) <= allowance,
    }


def misplaced_lines(units: List[Unit], translations: Dict[int, str], target_code: str) -> List[Dict]:
    """Dialogue lines whose translation fits another line of the episode better — the mark of a
    reply that lost its place: [{"id", "belongs_to", "evidence"}]."""
    dialogue = [u for u in units if u.kind == "dialogue"]
    if len(dialogue) < 4:
        return []
    try:
        from utils import line_alignment
        found = line_alignment.misplaced([u.text for u in dialogue],
                                         [translations.get(u.id) for u in dialogue], target_code)
    except Exception:
        return []
    return [{"id": dialogue[i].id, "belongs_to": dialogue[v["belongs_to"]].id, "evidence": v["evidence"]}
            for i, v in sorted(found.items())]


def describe_advisories(report: Dict, units: List[Unit], limit: int = 8) -> str:
    """Non-blocking findings worth a look before submitting."""
    by_id = {u.id: u for u in units}
    out: List[str] = []
    mis = report.get("misplaced") or []
    if mis:
        out.append(f"{len(mis)} line(s) look like the translation of another line (check them before submitting):")
        for m in mis[:limit]:
            other = by_id.get(m["belongs_to"])
            out.append(f"  {m['id']}| (fits line {m['belongs_to']}: {_norm(other.text)[:60] if other else '?'})")
        if len(mis) > limit:
            out.append(f"  ... and {len(mis) - limit} more")
    terms = report.get("glossary_warnings") or []
    if terms:
        out.append(f"{len(terms)} glossary term(s) not found in the translation of a line that uses them (leave a "
                   f"line as it is where the word is not meant as the term):")
        for w in terms[:limit]:
            out.append(f"  {w['id']}| {w['term']}: {w['expected']}")
        if len(terms) > limit:
            out.append(f"  ... and {len(terms) - limit} more")
    return "\n".join(out)


def write_answers(content: str, answers: Dict[int, str], clear: bool = False) -> str:
    """Put answers into a work file in place: each answered ``N|`` entry gets the new text (a
    multi-line answer continues on the following lines); notes, order and other entries stay.
    Empty answers are ignored, or with ``clear`` empty their entry (``N|``: not translated)."""
    out: List[str] = []
    skipping = False
    for raw in (content or "").splitlines():
        m = _NUMBERED.match(raw)
        if m:
            n = int(m.group(1))
            if n in answers and ((answers[n] or "").strip() or clear):
                first, *rest = (answers[n] or "").strip().splitlines() or [""]
                out.append(f"{n}| {first.strip()}".rstrip())
                out.extend(r.strip() for r in rest if r.strip())
                skipping = True
                continue
            skipping = False
            out.append(raw)
            continue
        if skipping and raw.strip() and not raw.lstrip().startswith("#"):
            continue  # the old continuation line of a replaced entry
        if not raw.strip():
            skipping = False
        out.append(raw)
    return "\n".join(out) + "\n"


def describe_problems(report: Dict, units: List[Unit], translations: Dict[int, str], limit: int = 12) -> str:
    """Human-readable summary of what blocks a submission, with the offending lines."""
    by_id = {u.id: u for u in units}
    out: List[str] = []
    if report["missing"]:
        ids = report["missing"]
        out.append(f"{len(ids)} line(s) have no translation: {_id_list(ids)}")
    if len(report["untranslated"]) > report["untranslated_allowance"]:
        ids = report["untranslated"]
        out.append(f"{len(ids)} line(s) are still in the source language:")
        for n in ids[:limit]:
            out.append(f"  {n}| {_norm(translations.get(n, ''))[:90]}   (source: {_norm(by_id[n].text)[:60]})")
        if len(ids) > limit:
            out.append(f"  ... and {len(ids) - limit} more")
    return "\n".join(out)


def _id_list(ids: List[int], limit: int = 30) -> str:
    shown = ", ".join(str(i) for i in ids[:limit])
    return shown + (f", ... (+{len(ids) - limit})" if len(ids) > limit else "")


def apply_translations(
    cues: List[Dict],
    units: List[Unit],
    translations: Dict[int, str],
    target_code: str,
    is_primary: bool = True,
) -> int:
    """Write each unit's translation onto every cue it stands for (Script Guard applied).

    Returns how many cues received text.
    """
    from utils.script_guard import normalize_confusables
    from utils.text_normalize import sanitize_translation_text

    written = 0
    for u in units:
        text = (translations.get(u.id) or "").strip()
        if not text:
            continue
        for ci in u.cues:
            if ci >= len(cues):
                continue
            cue = cues[ci]
            clean = sanitize_translation_text(text, source_text=cue.get("original", ""), target_lang_code=target_code)
            clean, _ = normalize_confusables(clean, target_code)
            cue.setdefault("translations", {})[target_code] = clean
            if is_primary:
                cue["translated"] = clean
            cue.pop("from_tm", None)
            written += 1
    return written



REVIEW_FILE = "review.json"   # written by the runner's second pass (services/runner/review.py)


def apply_review(cues: List[Dict], units: List[Unit], folder) -> Dict[str, int]:
    """Write the second pass's findings (the workspace's ``review.json``) onto the cues each unit stands for: a
    correction leaves a ``review_note`` (what was wrong, and the earlier text); a flag sets ``needs_review`` with
    ``review_issues`` (the problem and the suggestion), so the line shows up on the Review page."""
    import json
    from pathlib import Path
    path = Path(folder) / REVIEW_FILE
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"fixes": 0, "flags": 0}
    by_id = {u.id: u for u in units}
    counts = {"fixes": 0, "flags": 0}
    for kind in ("fixes", "flags"):
        for item in found.get(kind) or []:
            unit = by_id.get(item.get("id")) if isinstance(item, dict) else None
            if not unit:
                continue
            reason = str(item.get("reason") or "").strip() or "the review found a problem"
            for ci in unit.cues:
                if ci >= len(cues):
                    continue
                cue = cues[ci]
                if kind == "fixes":
                    cue["review_note"] = f"Corrected by the review: {reason}. Before: {item.get('before', '')}"
                else:
                    cue["needs_review"] = True
                    cue["review_issues"] = f"{reason} — suggested: {item.get('suggestion', '')}"
            counts[kind] += 1
    return counts
