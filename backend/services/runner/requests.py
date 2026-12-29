"""Sending a request to the CLI (or the Gemini API) and dealing with refusals: retry, set aside, another model family, split; the end-of-episode rescue of refused lines.

Part of the agent runner (services/agent_runner.py): ``AgentRunner`` inherits this mixin. Moved here unchanged
from that module; ``self`` is the runner.
"""

from __future__ import annotations

import copy
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from utils import storage
from services import agent_cli, agent_prompts as ap, agent_workspace as aw
from services.runner.common import API_PREFIX, SMALL_BLOCK, resolve_chunk_lines, SENSITIVE

# What a piece carries only for a direct Gemini API call; none of it applies to a CLI model.
API_CALL_KEYS = ("system_instruction", "cache_name", "cache_state", "on_cache_invalidated")


class RequestsMixin:
    def _ask(self, lane: int, model: str, build: Callable[..., str], units: List[aw.Unit], folder: Path, title: str,
             project: str, episode: str, tokens: List[int], refused: Optional[set] = None,
             start: Optional[Dict] = None, role: str = "agent_translate") -> Optional[Dict]:
        """One round: send the request. When a safety filter refuses it, its lines go into ``refused``
        (the episode's set-aside lines, sent on their own at the end) or, without that, the refusal is
        narrowed down (retry once, set the lines that usually trip it aside, try another model family,
        split). ``start``: flags for the first request (``after_rescue``, ``tried``); a model named
        ``api:<model>`` is called through the Gemini API.
        Returns the merged reply, or None when the work must stop (quota, failure, stop)."""
        exe = self._exe()
        engine = self.config["engine"]
        models = self._models()
        pieces = [{"units": units, "model": model, "tries": 0, "first": True, **(start or {})}]
        if pieces[0].get("after_rescue"):
            pieces[0]["tries"] = 1  # these lines were refused once already: no plain retry
        merged = {"answers": {}, "summary": "", "guide": "", "terms": [], "extra": 0, "seconds": 0.0,
                  "tokens_in": 0, "tokens_out": 0, "text": ""}
        while pieces:
            if self.stop_event.is_set():
                return None
            piece = pieces.pop(0)
            prompt = build(piece["units"], piece["first"])
            self._touch_pid()
            via_api = piece["model"].startswith(API_PREFIX)
            if via_api:
                api_model = piece["model"][len(API_PREFIX):]
                sys_inst = piece.get("system_instruction")
                cache_state = piece.get("cache_state")
                if isinstance(cache_state, dict):
                    cache_name = cache_state.get("cache_name")
                else:
                    cache_name = piece.get("cache_name")
                on_cache_invalidated = piece.get("on_cache_invalidated") if cache_name else None
                if sys_inst is not None or cache_name is not None or on_cache_invalidated is not None:
                    call_prompt = prompt
                    if sys_inst and call_prompt.startswith(sys_inst):
                        call_prompt = call_prompt[len(sys_inst):].lstrip("\n")
                    api_kwargs: Dict[str, Any] = {
                        "system_instruction": sys_inst,
                        "cache_name": cache_name,
                    }
                    if on_cache_invalidated is not None:
                        api_kwargs["on_cache_invalidated"] = on_cache_invalidated
                    try:
                        reply = self._api_call(
                            api_model,
                            call_prompt,
                            project,
                            episode,
                            **api_kwargs,
                        )
                    except TypeError:
                        reply = self._api_call(api_model, prompt, project, episode)
                else:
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
                    reply = agent_cli.call_model(engine, exe, piece["model"], prompt, agent_cli.call_dir(),
                                                 self.stop_event, on_proc=_on_proc)
                finally:
                    if unregister_proc is not None:
                        unregister_proc(lane, last_proc[0])
                    else:
                        with self.lock:
                            if last_proc[0] is None or self.procs.get(lane) is last_proc[0]:
                                self.procs.pop(lane, None)
            with self.lock:
                self.session["calls"] += 1
                self.session["tokens_in"] += reply.tokens_in
                self.session["tokens_out"] += reply.tokens_out
            tokens[0] += reply.tokens_in
            tokens[1] += reply.tokens_out
            if not via_api and reply.failure:  # failed CLI calls record usage immediately (0 returned)
                self._usage(piece["model"], lane, project, episode, reply, role=role,
                            lines_sent=len(piece["units"]), lines_returned=0)
            if reply.failure == "stopped":
                return None
            if reply.failure and not self._still_mine(folder, lane, title):
                return None  # cancelled while the request ran (cancel_task cut it off): not the model's failure
            if via_api and reply.failure:
                self.log(f"Lane {lane + 1}: the Gemini API did not translate {len(piece['units'])} line(s) "
                         f"({reply.message[:200]}).", "warn")
                if reply.failure != "blocked" and models:
                    alt = self._other_family(piece["model"], exclude=(*piece.get("tried", ()), piece["model"]))
                    if not alt:
                        first = models[0]
                        piece = {
                            **{k: v for k, v in piece.items() if k not in API_CALL_KEYS},
                            "model": first,
                            "tried": tuple(m for m in (*piece.get("tried", ()), piece["model"]) if m != first),
                        }
                reply.failure = "blocked"  # what the API cannot do goes on like a refusal: another model family
            if reply.failure == "blocked":
                kept = self._before_the_cut(reply.text, piece["units"])
                if kept:  # an output filter stopped the answer midway: keep the lines that came through
                    merged["answers"].update(kept)
                    merged["seconds"] += reply.seconds
                    self.log(f"Lane {lane + 1}: the safety filter cut the reply off after {len(kept) + 1} line(s); "
                             f"keeping the first {len(kept)}.", "warn")
                    piece = {**piece, "units": [u for u in piece["units"] if u.id not in kept]}
                if refused is not None:
                    refused.update(u.id for u in piece["units"])
                    self.log(f"Lane {lane + 1}: the safety filter refused {len(piece['units'])} line(s) of {title}; "
                             f"they are set aside and sent on their own when the rest is done.", "warn")
                    continue
                nxt = self._after_block(piece, models, lane)
                if nxt:
                    pieces[:0] = nxt
                else:
                    self.log(f"Lane {lane + 1}: the safety filter refuses line {piece['units'][0].id} of {title}; "
                             f"it stays untranslated for now.", "warn")
                continue
            if reply.failure:
                self._failure(reply, piece["model"], lane, title)
                return None
            ids = {u.id for u in piece["units"]}
            parsed = ap.parse_reply(reply.text, allowed=ids,
                                    two_line={u.id for u in piece["units"] if "\n" in u.text.strip()})
            if not via_api:
                self._usage(piece["model"], lane, project, episode, reply, role=role,
                            lines_sent=len(piece["units"]), lines_returned=len(parsed["answers"]))
            if parsed["answers"]:
                with self.lock:
                    self.consecutive_errors = 0
                self._recovered(piece["model"])
            merged["answers"].update(parsed["answers"])
            merged["extra"] += parsed["extra"]
            merged["summary"] = merged["summary"] or parsed["summary"]
            merged["guide"] = merged["guide"] or parsed["guide"]
            merged["terms"] += parsed["terms"]
            merged["seconds"] += reply.seconds
            merged["tokens_in"] += reply.tokens_in
            merged["tokens_out"] += reply.tokens_out
            merged["text"] = merged["text"] or reply.text
            if reply.tools_used:
                self.log(f"Lane {lane + 1}: the model used tools ({', '.join(map(str, reply.tools_used[:5]))}); its "
                         f"answer is still read from the reply.", "warn")
        return merged

    @staticmethod
    def _before_the_cut(text: str, units: List[aw.Unit]) -> Dict[int, str]:
        """The answers of a reply an output filter stopped midway (the CLI hands over what was written
        until then), without the last one, which the cut may have hit mid-line."""
        if not (text or "").strip():
            return {}
        answers = ap.parse_reply(text, allowed={u.id for u in units},
                                 two_line={u.id for u in units if "\n" in u.text.strip()})["answers"]
        if answers:
            answers.pop(max(answers))
        return answers

    def _after_block(self, piece: Dict, models: List[str], lane: int) -> List[Dict]:
        """A provider's safety filter refused a whole answer because of one or a few lines."""
        units = piece["units"]

        def _carried() -> Dict:
            carried = {
                k: piece[k]
                for k in ("tried", "after_rescue", *API_CALL_KEYS)
                if k in piece
            }
            state = carried.get("cache_state")
            if isinstance(state, dict) and not state.get("cache_name"):
                carried.pop("cache_name", None)
            return carried

        if piece.get("after_rescue") and not piece.get("isolated"):
            alt = self._other_family(piece["model"], exclude=(*piece.get("tried", ()), piece["model"]))
            if alt:
                self.log(f"Lane {lane + 1}: trying {alt} for {len(units)} refused line(s).", "warn")
                return [{**piece, "model": alt, "tried": (*piece.get("tried", ()), piece["model"])}]
            # nowhere else to send them: narrow the refusal down on the usual models, as below
        if piece["tries"] == 0 and len(units) > SMALL_BLOCK:
            self.log(f"Lane {lane + 1}: the safety filter refused {len(units)} lines; retrying once.", "warn")
            return [{**piece, "tries": 1}]
        if len(units) > 1 and not piece.get("isolated"):
            risky = [u for u in units if SENSITIVE.search(aw._norm(u.text))]
            rest = [u for u in units if u not in risky]
            if risky and rest:
                self.log(f"Lane {lane + 1}: setting aside {len(risky)} line(s) that often trip the filter; "
                         f"sending the other {len(rest)} on their own.", "warn")
                carried = _carried()
                return [{"units": rest, "model": piece["model"], "tries": 1, "isolated": True, "first": piece["first"], **carried},
                        {"units": risky, "model": piece["model"], "tries": 1, "isolated": True, "first": False, **carried}]
        if len(units) <= SMALL_BLOCK:
            own = piece["model"]
            fam = agent_cli.family(own[len(API_PREFIX):] if own.startswith(API_PREFIX) else own)
            for alt in models:
                if alt != piece["model"] and agent_cli.family(alt) != fam and self._available(alt) \
                        and alt not in piece.get("tried", ()):
                    self.log(f"Lane {lane + 1}: trying {alt} for {len(units)} refused line(s).", "warn")
                    return [{**piece, "model": alt, "tries": 1, "isolated": True,
                             "tried": (*piece.get("tried", ()), piece["model"])}]
        if len(units) > 1:
            mid = len(units) // 2
            self.log(f"Lane {lane + 1}: splitting {len(units)} refused lines to find the one the filter objects to.",
                     "warn")
            carried = _carried()
            return [{"units": units[:mid], "model": piece["model"], "tries": 1, "isolated": True,
                     "first": piece["first"], **carried},
                    {"units": units[mid:], "model": piece["model"], "tries": 1, "isolated": True,
                     "first": False, **carried}]
        return []

    def _api_call(
        self,
        model: str,
        prompt: str,
        project: str,
        episode: str,
        system_instruction: Optional[str] = None,
        cache_name: Optional[str] = None,
        on_cache_invalidated: Optional[Callable[[str], Any]] = None,
        role: str = "translation",
    ) -> agent_cli.Reply:
        """One request to the Gemini API through Omnisub's model seam (rate limiter, usage and cost
        telemetry, the Gemini safety setting). No text back counts as a failure, with the reason."""
        import asyncio
        from adk_agents.llm_factory import generate
        from utils import telemetry
        api_key = self._get_gemini_api_key()
        if api_key and not os.environ.get("GOOGLE_API_KEY"):
            os.environ["GOOGLE_API_KEY"] = api_key
        blocked: List[str] = []
        started = time.time()
        token = telemetry.usage_ctx.set({"project": project, "episode": episode})
        try:
            gen_kwargs: Dict[str, Any] = {
                "system_instruction": system_instruction,
                "cache_name": cache_name,
                "role": role,
                "on_blocked": blocked.append,
            }
            if on_cache_invalidated is not None:
                gen_kwargs["on_cache_invalidated"] = on_cache_invalidated
            text = asyncio.run(
                generate(
                    model,
                    prompt,
                    **gen_kwargs,
                )
            )
        except Exception as exc:
            return agent_cli.Reply(failure="error", message=f"{type(exc).__name__}: {exc}"[:300],
                                   seconds=time.time() - started)
        finally:
            telemetry.usage_ctx.reset(token)
        reply = agent_cli.Reply(text=text or "", seconds=time.time() - started)
        if not reply.text.strip():
            reply.failure = "blocked" if blocked else "error"
            reply.message = blocked[0] if blocked else "the answer was empty"
        return reply

    def _resolve_rescue_cache(
        self,
        project: str,
        api_model: str,
        system_instruction: Optional[str],
    ) -> Optional[str]:
        """Resolve or create a project context cache for Gemini API rescue calls when caching is enabled."""
        if not project or not api_model or not system_instruction:
            return None
        try:
            global_config = storage.load_global_config() or {}
            if not global_config.get("context_cache_enabled", True):
                return None
            project_meta = storage.load_resolved_project_metadata(project)
            if not isinstance(project_meta, dict):
                return None
            from utils.cache_manager import _make_slot_key, get_or_create_cache, persist_cache_metadata
            from utils.work_origin import is_japanese_work

            cache_meta_copy = dict(project_meta)
            target_lang = project_meta.get("target_language", "")
            cache_name, updated_meta = get_or_create_cache(
                cache_meta_copy,
                api_model,
                system_instruction,
                target_language=target_lang,
                structured=False,
                japanese_work=is_japanese_work(project_meta),
                ttl_seconds=global_config.get("context_cache_ttl_seconds"),
                prompt_family="rescue",
            )
            if isinstance(updated_meta, dict):
                try:
                    slot_key = _make_slot_key(api_model, target_lang, False, prompt_family="rescue")
                    persist_cache_metadata(project, updated_meta, slot_key=slot_key)
                except Exception:
                    pass
            return cache_name
        except Exception:
            return None

    def _make_rescue_cache_invalidator(
        self,
        project: str,
        api_model: str,
        cache_state: Dict[str, Optional[str]],
        on_clear: Optional[Callable[[], None]] = None,
    ) -> Callable[[Optional[str]], None]:
        """Build a stale-cache invalidation callback for the shared project rescue cache slot."""
        def _on_cache_invalidated(stale_name: Optional[str] = None) -> None:
            current_name = cache_state.get("cache_name")
            if not current_name:
                return
            if stale_name and current_name != stale_name:
                return
            target_name = stale_name or current_name
            cache_state["cache_name"] = None
            if on_clear is not None:
                on_clear()
            try:
                from utils.cache_manager import (
                    _make_slot_key,
                    invalidate_cache_slot,
                    persist_cache_metadata,
                )

                project_meta = (
                    storage.load_resolved_project_metadata(project) if project else None
                )
                if not isinstance(project_meta, dict) and project:
                    project_meta = storage.load_project_metadata(project)
                if isinstance(project_meta, dict):
                    meta_copy = copy.deepcopy(project_meta)
                    invalidate_cache_slot(
                        meta_copy,
                        api_model,
                        target_language=meta_copy.get("target_language", ""),
                        structured=False,
                        stale_cache_name=target_name,
                        prompt_family="rescue",
                    )
                    slot_key = _make_slot_key(
                        api_model, meta_copy.get("target_language", ""), False, prompt_family="rescue",
                    )
                    persist_cache_metadata(project, meta_copy, slot_key=slot_key)
            except Exception:
                pass

        return _on_cache_invalidated

    def _has_gemini_api_key(self) -> bool:
        return bool(self._get_gemini_api_key())

    def _get_gemini_api_key(self) -> str:
        from routers.settings import get_api_key
        return get_api_key() or ""

    def _rescue_model(self, project: str) -> Optional[str]:
        """The Gemini API model for lines the CLI model's filter refused; None when the second engine is off
        (services/engine_policy.py), there is no Gemini API key, or the project translates with a local model."""
        from services import engine_policy
        if not engine_policy.crosses_refusals() or not self._has_gemini_api_key():
            return None
        model = (self.config.get("rescue_model") or "").strip()
        if not model:
            try:
                from utils.model_resolver import resolve_model
                model = resolve_model("translation", (storage.load_resolved_project_metadata(project) if project else None) or {})
            except Exception:
                model = ""
        if not model or model.lower().startswith("local"):
            return None
        return model

    def _other_family(self, model: str, exclude: Tuple[str, ...] = ()) -> Optional[str]:
        """The first usable CLI model of another family than ``model`` (the Gemini API counts as Gemini)."""
        fam = agent_cli.family(model[len(API_PREFIX):] if model.startswith(API_PREFIX) else model)
        for alt in self._models():
            if alt and alt not in exclude and agent_cli.family(alt) != fam and self._available(alt):
                return alt
        return None

    def _rescue_target(self, project: str, model: str) -> Optional[str]:
        api = self._rescue_model(project)
        return API_PREFIX + api if api else self._other_family(model, exclude=(model,))

    def _rescue(self, lane: int, model: str, folder: Path, title: str, ctx: Dict, units: List[aw.Unit],
                by_id: Dict[int, aw.Unit], refused: set, code: str, needs, current, *, tokens: List[int],
                project: str, episode: str) -> bool:
        """The lines set aside after a refusal, sent on their own now that the rest of the episode is
        translated (so each comes with the translated lines around it): to the Gemini API, else to a
        model of another family. Returns False when the work must stop (the episode resumes later)."""
        todo = [u for u in units if u.id in refused and needs(u, current())]
        target = self._rescue_target(project, model)
        if not todo or not target:
            return True
        where = f"the Gemini API ({target[len(API_PREFIX):]})" if target.startswith(API_PREFIX) else target
        self.log(f"Lane {lane + 1}: sending the {len(todo)} refused line(s) of {title} to {where}.")
        need_summary = ctx["whole"] and not self._summary(folder)  # the refused part was the one asked for it
        parts = self._chunks(todo, resolve_chunk_lines(self.config, target))
        from services.runner.episode import CHUNK_ZERO_PROGRESS
        start_opts: Dict = {"after_rescue": True, "tried": (model,)}
        if target.startswith(API_PREFIX):
            api_model = target[len(API_PREFIX):]
            static_inst = (ctx.get("static") or "").strip() or None
            if static_inst:
                start_opts["system_instruction"] = static_inst
            cache_name = self._resolve_rescue_cache(project, api_model, static_inst)
            if cache_name:
                cache_state: Dict[str, Optional[str]] = {"cache_name": cache_name}
                _on_rescue_cache_invalidated = self._make_rescue_cache_invalidator(
                    project,
                    api_model,
                    cache_state,
                    on_clear=lambda: start_opts.pop("cache_name", None),
                )
                start_opts["cache_name"] = cache_name
                start_opts["cache_state"] = cache_state
                start_opts["on_cache_invalidated"] = _on_rescue_cache_invalidated
        for k, chunk in enumerate(parts):
            part = "refused lines" + (f", part {k + 1} of {len(parts)}" if len(parts) > 1 else "")
            ok = self._chunk(lane, target, folder, title, ctx, units, by_id, chunk, code, needs, current, part=part,
                             first_part=False, last=k == len(parts) - 1, tokens=tokens, project=project,
                             episode=episode, start=dict(start_opts), extras=need_summary,
                             around_done=True)
            if ok == CHUNK_ZERO_PROGRESS:
                break
            if not ok:
                return False
        return True
