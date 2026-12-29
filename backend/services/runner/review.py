"""The second pass over a translated episode: a reviewer request per part checks meaning, agreement, names and
placement against the English, and only real errors change.

Part of the agent runner (services/agent_runner.py): ``AgentRunner`` inherits this mixin; ``self`` is the runner.

The ``review`` setting decides what happens to what the reviewer finds:

* ``fix`` (default): corrections it is sure of replace the translation; the ones it is unsure of are left as they
  are and flagged for the Review page, with its suggestion. So is a correction that breaks something the
  translation had right (a tag, a glossary term, the alphabet: ``utils.qc_funnel.validate_line``).
* ``flag``: nothing changes; every finding is flagged for the Review page.
* ``off``: no second pass.

Findings go to the workspace's ``review.json``; the submit writes them onto the episode's cues (``review_note``
for a correction, ``needs_review`` + ``review_issues`` for a flag). A review that fails or is refused never holds
the episode up: it is submitted as translated.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from services import agent_cli, agent_prompts as ap, agent_workspace as aw
from services.runner.common import API_PREFIX, _human, resolve_chunk_lines
from utils.language_profiles import get_profile
from utils.qc_funnel import build_validation_kwargs, new_validator_issues
from utils.review_pipeline import _NON_LETTER_RE, _compile_person_pattern, _visible_text

REVIEW_MODES = ("fix", "flag", "off")
REVIEW_FILE = "review.json"
_STOP_REVIEW_FAILURES = ("quota", "rate", "auth")


class ReviewMixin:
    def _review_mode(self) -> str:
        mode = str(self.config.get("review") or "fix").lower()
        return mode if mode in REVIEW_MODES else "fix"

    def _review_float_setting(self, key: str, default: float) -> float:
        raw = self.config.get(key)
        if raw is None or isinstance(raw, bool):
            return default
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return default
        if val != val or val in (float("inf"), float("-inf")):
            return default
        return max(0.0, min(1.0, val))

    @staticmethod
    def _episode_sampled_in(project: str, episode: str, sample_pct: float) -> bool:
        """Deterministically decide whether an episode falls inside ``sample_pct`` (matches atomic_runner)."""
        if sample_pct <= 0.0:
            return False
        if sample_pct >= 1.0:
            return True
        bucket = int(hashlib.sha256(f"{project}/{episode}".encode("utf-8")).hexdigest(), 16) % 10000
        return bucket < sample_pct * 10000

    @staticmethod
    def _select_review_units(done: List[aw.Unit], cur: Dict[int, str], glossary: Dict, code: str,
                             max_pct: float) -> List[aw.Unit]:
        """Deterministically select high-risk translated units for review, capped at ``max_pct``.

        Uses the same risk signals as ``utils.review_pipeline.select_lines_for_review``:
        +3 glossary person/character name in visible source text
        +3 high Latin character ratio (>0.3) in visible target text on non-Latin target scripts
        +2 target length >1.5x source length (expansion / CPS risk)
        +1 dialogue marker (? or !) at end of visible source text
        +1 first or last line of the episode (context boundary)
        """
        if not done or max_pct <= 0.0:
            return []
        if max_pct >= 1.0:
            return list(done)

        person_pattern = _compile_person_pattern(glossary)

        profile = get_profile(code)
        check_latin = profile is not None and "LATIN" not in profile.scripts

        total = len(done)
        candidates = []
        for i, u in enumerate(done):
            visible_original = _visible_text(u.text)
            visible_translated = _visible_text(cur.get(u.id, ""))
            if not visible_original or not visible_translated:
                continue

            score = 0
            if person_pattern is not None and person_pattern.search(visible_original):
                score += 3
            if check_latin:
                cleaned_trans = _NON_LETTER_RE.sub("", visible_translated)
                if cleaned_trans:
                    latin_chars = sum(1 for c in cleaned_trans if "A" <= c <= "Z" or "a" <= c <= "z")
                    if latin_chars / len(cleaned_trans) > 0.3:
                        score += 3
            if len(visible_translated) > len(visible_original) * 1.5:
                score += 2
            stripped = visible_original.rstrip()
            if stripped.endswith("?") or stripped.endswith("!"):
                score += 1
            if i == 0 or i == total - 1:
                score += 1

            if score >= 2:
                candidates.append((i, score))

        if not candidates:
            return []

        candidates.sort(key=lambda x: (-x[1], x[0]))
        max_count = max(1, int(total * max_pct))
        selected_indices = sorted(idx for idx, _ in candidates[:max_count])
        return [done[idx] for idx in selected_indices]

    def _review(self, lane: int, model: str, folder: Path, title: str, ctx: Dict, units: List[aw.Unit], code: str,
                needs, current, *, tokens: List[int], project: str, episode: str) -> bool:
        """Review selected translated units part by part. False only when the episode must stop here (stopped,
        cancelled); a failed request never blocks submission."""
        from utils.glossary_judgment import GLOSSARY_INSTRUCTION, brief_lines
        mode = self._review_mode()
        if mode == "off":
            return True
        sample_pct = self._review_float_setting("review_episode_sample_pct", 1.0)
        if not self._episode_sampled_in(project, episode, sample_pct):
            self.log(f"Lane {lane + 1}: skipped review of {title} (not in episode sample {sample_pct:.0%}).")
            return True
        work = folder / aw.WORK_FILE
        cur = current()
        done = [u for u in units if not needs(u, cur)]
        if not done:
            return True
        max_pct = self._review_float_setting("review_max_pct", 0.25)
        selected = self._select_review_units(done, cur, ctx.get("glossary") or {}, code, max_pct)
        if not selected:
            self.log(f"Lane {lane + 1}: skipped review of {title} (no high-risk candidate lines).")
            return True
        filtered = len(selected) < len(done)
        parts = self._chunks(selected, resolve_chunk_lines(self.config, model))
        found = {"fixes": [], "flags": []}
        check = build_validation_kwargs(ctx.get("glossary"), code, getattr(ctx.get("matcher"), "vocab", None) or None)
        started = time.time()
        via_api = model.startswith(API_PREFIX)
        review_sys_inst: Optional[str] = None
        review_cache_state: Optional[Dict[str, Optional[str]]] = None
        on_review_cache_invalidated: Optional[Callable[[Optional[str]], None]] = None
        if via_api:
            api_model = model[len(API_PREFIX):]
            review_sys_inst = (ctx.get("static") or "").strip() or None
            cache_name = self._resolve_rescue_cache(project, api_model, review_sys_inst)
            if cache_name:
                review_cache_state = {"cache_name": cache_name}
                on_review_cache_invalidated = self._make_rescue_cache_invalidator(
                    project,
                    api_model,
                    review_cache_state,
                )
        for k, part_units in enumerate(parts):
            if self.stop_event.is_set() or not self._still_mine(folder, lane, title):
                return False
            part = f"part {k + 1} of {len(parts)}" if len(parts) > 1 else ""
            cur = current()
            self._lane_set(lane, state=f"reviewing {len(part_units)} line(s){f' ({part})' if part else ''}")
            around = self._review_around_done(units, part_units, cur, needs) if filtered else None
            prompt = ap.review_prompt(
                ctx["static"], title=title, part=part,
                glossary_lines=brief_lines(ctx["matcher"].find_all([u.text for u in part_units])),
                glossary_note=GLOSSARY_INSTRUCTION,
                characters=self._characters(project, ctx["glossary"], [u.text for u in part_units]),
                units=part_units, current=cur, around=around)
            if via_api:
                active_cache = review_cache_state.get("cache_name") if review_cache_state is not None else None
                reply = self._review_request(
                    lane,
                    model,
                    prompt,
                    project,
                    episode,
                    system_instruction=review_sys_inst,
                    cache_name=active_cache,
                    on_cache_invalidated=on_review_cache_invalidated if active_cache else None,
                )
            else:
                reply = self._review_request(lane, model, prompt, project, episode)
            tokens[0] += reply.tokens_in
            tokens[1] += reply.tokens_out
            if reply.failure == "stopped":
                return False
            if reply.failure:
                if reply.failure in _STOP_REVIEW_FAILURES:
                    self._failure(reply, model, lane, title)
                    if not self._still_mine(folder, lane, title):
                        return False
                    self.log(f"Lane {lane + 1}: the review{f' of {part}' if part else ''} of {title} stopped "
                             f"({reply.message[:160] or reply.failure}); remaining review skipped and episode submitted "
                             f"as translated.", "warn")
                    break
                if not self._still_mine(folder, lane, title):
                    return False
                self.log(f"Lane {lane + 1}: the review{f' of {part}' if part else ''} of {title} did not run "
                         f"({reply.message[:160] or reply.failure}); it is submitted as translated.", "warn")
                continue
            by_id = {u.id: u for u in part_units}
            result = ap.parse_review(reply.text, allowed=set(by_id))
            fixes, flags = result["fixes"], dict(result["flags"])
            applied: Dict[int, str] = {}
            for uid, (text, reason) in fixes.items():
                before = cur.get(uid, "")
                if text.strip() == before.strip():
                    continue
                if aw.looks_untranslated(by_id[uid].text, text, code):
                    continue   # a "correction" back into English is no correction
                if mode == "flag":
                    flags[uid] = (text, reason)
                    continue
                broken = new_validator_issues(by_id[uid].text, before, text, code, **check)
                if broken:   # the translation stays; a person decides
                    flags[uid] = (text, f"{reason or 'the review found a problem'} (not applied: {', '.join(broken)})")
                    continue
                applied[uid] = text
                found["fixes"].append({"id": uid, "before": before, "after": text, "reason": reason})
            if applied:
                work.write_text(aw.write_answers(work.read_text(encoding="utf-8"), applied), encoding="utf-8")
            for uid, (text, reason) in flags.items():
                if uid not in applied:
                    found["flags"].append({"id": uid, "suggestion": text, "reason": reason})
            self.log(f"Lane {lane + 1}: review{f' ({part})' if part else ''} — {len(applied)} corrected, "
                     f"{len([f for f in found['flags'] if f['id'] in by_id])} flagged for a person, in "
                     f"{_human(reply.seconds)} ({reply.tokens_in:,} tokens in / {reply.tokens_out:,} out).")
        if found["fixes"] or found["flags"]:
            (folder / REVIEW_FILE).write_text(json.dumps(found, ensure_ascii=False, indent=1), encoding="utf-8")
        self.log(f"Lane {lane + 1}: reviewed {title} in {_human(time.time() - started)}: "
                 f"{len(found['fixes'])} line(s) corrected, {len(found['flags'])} flagged.",
                 "ok" if not found["flags"] else "info")
        return True

    def _review_request(
        self,
        lane: int,
        model: str,
        prompt: str,
        project: str,
        episode: str,
        system_instruction: Optional[str] = None,
        cache_name: Optional[str] = None,
        on_cache_invalidated: Optional[Callable[[str], Any]] = None,
    ) -> agent_cli.Reply:
        """One review request on the lane's model (a model named ``api:<model>`` through the Gemini API)."""
        self._touch_pid()
        if model.startswith(API_PREFIX):
            api_model = model[len(API_PREFIX):]
            call_prompt = prompt
            if system_instruction:
                if call_prompt.startswith(system_instruction):
                    call_prompt = call_prompt[len(system_instruction):].lstrip("\n")
                elif call_prompt.lstrip().startswith(system_instruction):
                    stripped_prompt = call_prompt.lstrip()
                    call_prompt = stripped_prompt[len(system_instruction):].lstrip("\n")
            api_kwargs: Dict[str, Any] = {
                "system_instruction": system_instruction,
                "cache_name": cache_name,
                "role": "review",
            }
            if on_cache_invalidated is not None:
                api_kwargs["on_cache_invalidated"] = on_cache_invalidated
            try:
                reply = self._api_call(api_model, call_prompt, project, episode, **api_kwargs)
            except TypeError:
                reply = self._api_call(api_model, prompt, project, episode)
        else:
            register_proc = getattr(self, "_register_proc", None)
            unregister_proc = getattr(self, "_unregister_proc", None)
            last_proc: List[Any] = [None]

            def _on_proc(p: Any) -> None:
                last_proc[0] = p
                if register_proc is not None:
                    register_proc(lane, p)
                else:
                    with self.lock:
                        if self.stop_event.is_set():
                            agent_cli.kill_process(p)
                        else:
                            self.procs[lane] = p

            try:
                reply = agent_cli.call_model(self.config["engine"], self._exe(), model, prompt, agent_cli.call_dir(),
                                             self.stop_event, on_proc=_on_proc)
            finally:
                if unregister_proc is not None:
                    unregister_proc(lane, last_proc[0])
                else:
                    with self.lock:
                        if last_proc[0] is None or self.procs.get(lane) is last_proc[0]:
                            self.procs.pop(lane, None)
            self._usage(model, lane, project, episode, reply, role="agent_review")
        with self.lock:
            self.session["calls"] += 1
            self.session["tokens_in"] += reply.tokens_in
            self.session["tokens_out"] += reply.tokens_out
        return reply
