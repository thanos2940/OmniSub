"""Who translates: the first engine and what the other one does.

Omnisub has two engines:

* ``agent``: an agent CLI (Antigravity ``agy``, Claude Code, Gemini CLI) signed in on the server, driven by the
  runner (services/agent_runner.py). Uses the CLI's own plan or subscription.
* ``model``: the Gemini API with the stored key, driven by the background worker (services/background_worker.py).

``translation_engine`` is the first engine. ``second_engine`` says what the other one does:

* ``off``: nothing. Only the first engine translates. Lines the agent CLI refuses go to another model family of the
  same CLI, or stay untranslated and are reported.
* ``refused`` (the default): the other engine translates only the lines the first one refuses or leaves out. With the
  agent CLI first, those go to the Gemini API at the end of the episode. With the Gemini API first, the lines it
  could not translate go to the agent CLI before the episode is saved.
* ``standby``: that, and the other engine also takes whole episodes while the first cannot translate. The agent CLI
  cannot when its runner is stopped, the CLI is missing or signed out, or every model is paused for quota. The
  Gemini API cannot when it has no key or its daily limit is used up.
* ``both``: both engines take episodes from the queue at the same time (faster; each keeps its own limits).

An episode the runner has started stays with the runner while it holds it (its workspace keeps the work so far).
``options.engine`` on a queue item is a hand-over: ``"agent"`` for an episode given to the runner (the worker hit
its daily limit, or an agent asked for it), ``"model"`` for one given to the worker (the runner gave up on it). An
engine that does not take the queue still takes what was handed to it.

"Pause translations" pauses both engines.
"""

from __future__ import annotations

import logging
import os
from typing import Dict, Optional

logger = logging.getLogger("omnisub.engine_policy")

ENGINES = ("agent", "model")
SECOND_MODES = ("off", "refused", "standby", "both")
DEFAULT_SECOND = "refused"
NAMES = {"agent": "the agent CLI", "model": "the Gemini API"}


def _cfg(cfg: Optional[Dict]) -> Dict:
    if cfg is not None:
        return cfg
    from utils import storage
    try:
        return storage.load_global_config() or {}
    except Exception:
        return {}


def first(cfg: Optional[Dict] = None) -> str:
    """The first engine ("agent" or "model")."""
    value = _cfg(cfg).get("translation_engine", "agent")
    return value if value in ENGINES else "agent"


def other(engine: str) -> str:
    return "model" if engine == "agent" else "agent"


def second_mode(cfg: Optional[Dict] = None) -> str:
    value = str(_cfg(cfg).get("second_engine") or DEFAULT_SECOND).strip().lower()
    return value if value in SECOND_MODES else DEFAULT_SECOND


def role(engine: str, cfg: Optional[Dict] = None) -> str:
    """"first", "second" (it does something: refused lines or more) or "off"."""
    cfg = _cfg(cfg)
    if engine == first(cfg):
        return "first"
    return "off" if second_mode(cfg) == "off" else "second"


def crosses_refusals(cfg: Optional[Dict] = None) -> bool:
    """Lines one engine refuses or leaves out go to the other one."""
    return second_mode(cfg) != "off"


def can_take_over(engine: str, cfg: Optional[Dict] = None) -> bool:
    """``engine`` may take whole episodes at some point: it is first, or second in standby or both."""
    cfg = _cfg(cfg)
    return engine == first(cfg) or second_mode(cfg) in ("standby", "both")


def runner_needed(cfg: Optional[Dict] = None) -> bool:
    """The runner's lanes should be up: the agent CLI translates episodes (first, or second in standby/both)."""
    return can_take_over("agent", cfg)


def takes_queue(engine: str, cfg: Optional[Dict] = None) -> bool:
    """Whether ``engine`` may take waiting episodes from the queue now (beyond those handed to it)."""
    cfg = _cfg(cfg)
    if engine == first(cfg):
        return True
    mode = second_mode(cfg)
    if mode == "both":
        return True
    if mode == "standby":
        return not available(first(cfg), cfg)
    return False


# ------------------------------------------------------------------ can an engine translate right now

def has_gemini_key() -> bool:
    if os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY"):
        return True
    try:
        from routers.settings import get_api_key
        return bool(get_api_key())
    except Exception:
        return False


def agent_available() -> bool:
    """The runner is working and at least one of its models is not paused for quota."""
    try:
        from services import agent_runner
        runner = agent_runner.current_runner()
        if runner is None or not runner.enabled or not runner.running():
            return False
        if runner.stop_event.is_set() or runner.draining.is_set():
            return False
        model, _ = runner._pick()
        return model is not None
    except Exception as exc:
        logger.debug(f"Could not tell whether the agent runner can translate: {exc}")
        return False


def model_available(cfg: Optional[Dict] = None) -> bool:
    """A Gemini API key is stored and the translation model (or its fallback) has daily quota left."""
    if not has_gemini_key():
        return False
    try:
        from utils.model_resolver import resolve_model
        from utils.rate_limiter import per_model_rate_limiter
        model = resolve_model("translation", {}, check_exhaustion=True, daily_limit_policy="auto_fallback")
        if not model or str(model).lower().startswith("local"):
            return True
        return model not in per_model_rate_limiter.exhausted_models()
    except Exception as exc:
        logger.debug(f"Could not tell whether the Gemini API can translate: {exc}")
        return True


def available(engine: str, cfg: Optional[Dict] = None) -> bool:
    return agent_available() if engine == "agent" else model_available(cfg)


def handover_target(from_engine: str, cfg: Optional[Dict] = None) -> Optional[str]:
    """Where an episode ``from_engine`` cannot finish goes (its quota is used up, it gave up on it): the other
    engine when that one may take episodes and can translate now; None otherwise."""
    cfg = _cfg(cfg)
    to = other(from_engine)
    if can_take_over(to, cfg) and available(to, cfg):
        return to
    return None


def state(cfg: Optional[Dict] = None) -> Dict:
    """For the Activity page and the settings: who is first, what the second does, and whether each can work."""
    cfg = _cfg(cfg)
    out = {"first": first(cfg), "second_engine": second_mode(cfg), "engines": {}}
    for engine in ENGINES:
        out["engines"][engine] = {
            "role": role(engine, cfg),
            "takes_queue": takes_queue(engine, cfg),
            "available": available(engine, cfg),
        }
    return out


def describe(cfg: Optional[Dict] = None) -> str:
    """One sentence for logs and notices."""
    cfg = _cfg(cfg)
    one, mode = first(cfg), second_mode(cfg)
    two = NAMES[other(one)]
    tail = {
        "off": "",
        "refused": f"; {two} translates the lines it refuses",
        "standby": f"; {two} takes the lines it refuses, and the queue while it cannot translate",
        "both": f"; {two} translates the queue alongside it",
    }[mode]
    return f"{NAMES[one][0].upper()}{NAMES[one][1:]} translates first{tail}."
