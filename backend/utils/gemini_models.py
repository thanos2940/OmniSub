"""What a Gemini API model accepts, for the requests Omnisub builds.

Thinking (Gemini 2.5 and later) is billed as output, so mechanical passes ask for a budget of 0. Which
models take a thinking setting cannot be read reliably from a name: the ``-latest`` aliases
(``gemini-flash-latest``, ``gemini-flash-lite-latest``, ``gemini-pro-latest``) carry no version and move
to newer models over time, and some models only work in thinking mode. So:

* ``thinking_config(model, budget)`` sends the budget to every Gemini model except the generations that
  had no thinking (1.x, 2.0) and Gemma, never 0 to a Pro model, and nothing to a model the API has
  already refused it for;
* ``drop_rejected_thinking(model, config, exc)``: when the API answers 400 about the thinking setting,
  the model is remembered (for this process) and the setting is removed from the request, which the
  caller then sends once more. Anything else is left to the caller.
* ``relax_rejected_config(model, config, exc)``: the same for a 400 that names no setting at all ("Request
  contains an invalid argument.", what a ``-latest`` alias answers once it points to a model that takes
  neither setting): first the thinking setting goes, then the safety thresholds, each remembered per model.
"""

import logging
import re
import threading
from typing import Any, Optional, Set

logger = logging.getLogger("omnisub.gemini_models")

_NO_THINKING_GENERATIONS = re.compile(r"^(models/)?(gemini-(1\.|2\.0)|gemma-)")

_lock = threading.Lock()
_refused: Set[str] = set()  # models whose API refused all thinking settings: send none from now on
_prefer_minimal: Set[str] = set()  # gemini-3* models that prefer thinking_level="minimal" over thinking_budget=0
_minimal_refused: Set[str] = set()  # models whose API also refused thinking_level="minimal"
_safety_refused: Set[str] = set()  # models whose API refused the safety thresholds: Google's defaults apply
_GENERIC_400 = "request contains an invalid argument"
_CACHED_CONTENT_MARKERS = (
    "cachedcontent",
    "cached_content",
    "cached content",
    "cachedcontents/",
)


def is_stale_cache_error(exc: BaseException) -> bool:
    """True when Gemini rejects a request because its CachedContent handle is expired or missing."""
    text = str(exc).lower()
    if not any(marker in text for marker in _CACHED_CONTENT_MARKERS):
        return False
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if code in (400, 404):
        return True
    return (
        "404" in text
        or "not_found" in text
        or "not found" in text
        or "400" in text
        or "invalid_argument" in text
        or "invalid argument" in text
    )


def _key(model: Optional[str]) -> str:
    m = (model or "").strip().lower()
    return m[len("models/"):] if m.startswith("models/") else m


def _is_gemini_3(m: str) -> bool:
    return m.startswith("gemini-3")


def _supports_thinking_level() -> bool:
    try:
        from google.genai import types
        fields = getattr(types.ThinkingConfig, "model_fields", None)
        if fields is not None:
            return "thinking_level" in fields
        return hasattr(types.ThinkingConfig(), "thinking_level")
    except Exception:
        return False


def _minimal_thinking_config():
    if not _supports_thinking_level():
        return None
    try:
        from google.genai import types
        return types.ThinkingConfig(thinking_level="minimal")
    except Exception:
        return None


def supports_thinking(model: Optional[str]) -> bool:
    m = _key(model)
    if not m or _NO_THINKING_GENERATIONS.match(m):
        return False
    return m.startswith("gemini-") or "thinking" in m


def thinking_config(model: Optional[str], budget: Optional[int]):
    """The ThinkingConfig to send with a request, or None to leave the model's default."""
    if budget is None or budget < 0 or not supports_thinking(model):
        return None
    m = _key(model)
    with _lock:
        if m in _refused:
            return None
        prefer_min = m in _prefer_minimal
    if budget == 0 and "pro" in m:  # Pro models only work in thinking mode
        return None
    if budget == 0 and prefer_min:
        cfg = _minimal_thinking_config()
        if cfg is not None:
            return cfg
    try:
        from google.genai import types
        return types.ThinkingConfig(thinking_budget=budget)
    except Exception:  # an SDK without thinking support: keep the model default
        return None


def refused(model: Optional[str]) -> bool:
    """True once the API has refused a thinking setting for this model."""
    with _lock:
        return _key(model) in _refused


def is_thinking_rejection(exc: BaseException) -> bool:
    """A 400 from the API about the thinking setting (e.g. "Budget 0 is invalid. This model only works in
    thinking mode." or "Thinking is not supported by this model.")."""
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    text = str(exc).lower()
    if code != 400 and "400" not in text[:40] and "invalid_argument" not in text:
        return False
    return "thinking" in text or "budget" in text


def _is_generic_400(exc: BaseException) -> bool:
    """A 400 that says only "Request contains an invalid argument." (an invalid API key says so itself)."""
    return _GENERIC_400 in str(exc).lower()


def is_recoverable_config_400(exc: BaseException) -> bool:
    """True for a 400 that callers may recover from via ``relax_rejected_config``."""
    return is_thinking_rejection(exc) or _is_generic_400(exc)


def safety_refused(model: Optional[str]) -> bool:
    """True once the API has refused the safety thresholds for this model."""
    with _lock:
        return _key(model) in _safety_refused


def relax_rejected_config(model: Optional[str], config: Any, exc: BaseException) -> Optional[str]:
    """If ``exc`` is a 400 about a setting Omnisub adds (thinking, or safety thresholds), or a 400 that names
    no setting while ``config`` carries one: clear one setting on ``config``, remember it for the model, and
    return what was dropped ("thinking" or "safety"; send the request again). Otherwise None."""
    if config is None:
        return None
    generic = _is_generic_400(exc)
    if getattr(config, "thinking_config", None) is not None and (generic or is_thinking_rejection(exc)):
        return "thinking" if drop_rejected_thinking(model, config, exc, generic_ok=True) else None
    text = str(exc).lower()
    if getattr(config, "safety_settings", None) and (generic or ("400" in text[:40] and ("safety" in text or "harm" in text))):
        m = _key(model)
        with _lock:
            first = m not in _safety_refused
            _safety_refused.add(m)
        if first:
            logger.warning(f"Gemini model '{model}' refused the safety thresholds ({str(exc)[:160]}); "
                           f"sending its requests with Google's defaults.")
        try:
            config.safety_settings = None
        except Exception:
            return None
        return "safety"
    return None


def drop_rejected_thinking(model: Optional[str], config: Any, exc: BaseException, generic_ok: bool = False) -> bool:
    """If ``exc`` is the API refusing ``config``'s thinking setting (with ``generic_ok``, also a 400 that names
    no setting): for gemini-3* models rejecting thinking_budget=0, try thinking_level="minimal" first if
    supported by the SDK; otherwise remember the model, clear the setting on ``config`` and return True
    (send the request again). Otherwise False."""
    if config is None or getattr(config, "thinking_config", None) is None:
        return False
    if not (is_thinking_rejection(exc) or (generic_ok and _is_generic_400(exc))):
        return False
    m = _key(model)
    cur_tc = config.thinking_config
    was_budget_zero = (
        getattr(cur_tc, "thinking_budget", None) == 0
        and getattr(cur_tc, "thinking_level", None) is None
    )

    if _is_gemini_3(m) and was_budget_zero:
        with _lock:
            already_minimal_refused = m in _minimal_refused
        if not already_minimal_refused:
            minimal_cfg = _minimal_thinking_config()
            if minimal_cfg is not None:
                with _lock:
                    first = m not in _prefer_minimal
                    _prefer_minimal.add(m)
                if first:
                    logger.warning(
                        f"Gemini model '{model}' refused thinking_budget=0 ({str(exc)[:160]}); "
                        f"retrying with thinking_level='minimal'."
                    )
                try:
                    config.thinking_config = minimal_cfg
                    return True
                except Exception:
                    pass

    with _lock:
        if getattr(cur_tc, "thinking_level", None) is not None:
            _minimal_refused.add(m)
            _prefer_minimal.discard(m)
        first = m not in _refused
        _refused.add(m)
    if first:
        logger.warning(f"Gemini model '{model}' refused the thinking setting ({str(exc)[:160]}); "
                       f"sending its requests without one.")
    try:
        config.thinking_config = None
    except Exception:
        return False
    return True


def forget_refusals() -> None:
    """For tests."""
    with _lock:
        _refused.clear()
        _prefer_minimal.clear()
        _minimal_refused.clear()
        _safety_refused.clear()
