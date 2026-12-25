"""
Direct google-genai call for the cloud path.

Used by the unified ``generate()`` seam (and the context-caching path, Plan 02).
v2 additions:
  - per-call ``thinking_budget`` (D2): Gemini 2.5+ models think by default and bill
    thinking tokens as output — mechanical passes (translation/repair/summary) set 0
    (utils/gemini_models.py decides what each model accepts);
  - usage telemetry (D8): every response's usage_metadata is recorded.
Every request carries Omnisub's Gemini safety thresholds (utils/gemini_safety.py); an answer a
filter stopped is logged with the reason and reported to ``on_blocked``.
"""

import asyncio
import hashlib
import inspect
import logging
import os
import threading
from typing import Any, Callable, Dict, Optional, Tuple

logger = logging.getLogger("omnisub.cached_translator")

_client_lock = threading.Lock()
_client_cache: Dict[Tuple[str, Any], Any] = {}


def _get_client(api_key: Optional[str] = None):
    """Return a cached thread-safe genai.Client keyed by sha256 of api_key."""
    from google import genai
    effective_key = api_key or os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY") or ""
    key_hash = hashlib.sha256(effective_key.encode("utf-8")).hexdigest()
    # Key by (sha256(api_key), genai.Client) so monkeypatched test clients never collide.
    cache_key = (key_hash, genai.Client)
    with _client_lock:
        client = _client_cache.get(cache_key)
        if client is None:
            client = genai.Client(api_key=api_key) if api_key else genai.Client()
            _client_cache[cache_key] = client
        return client


def clear_client_cache() -> None:
    """Clear the cached genai.Client instances (for tests)."""
    with _client_lock:
        _client_cache.clear()


def _inject_request_rules(user_prompt: str, request_rules: str) -> str:
    """Inject per-request output rules into user_prompt immediately before the first numbered cue."""
    rules_text = (request_rules or "").strip()
    if not rules_text:
        return user_prompt

    lines = user_prompt.splitlines()
    cue_idx = None
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("1| ") or (stripped.startswith("1|") and len(stripped) > 2 and stripped[2] != "|"):
            cue_idx = idx
            break

    if cue_idx is not None:
        prefix = "\n".join(lines[:cue_idx]).rstrip()
        cues = "\n".join(lines[cue_idx:])
        if prefix:
            return f"{prefix}\n\n{rules_text}\n\n{cues}"
        return f"{rules_text}\n\n{cues}"

    if user_prompt:
        return f"{rules_text}\n\n{user_prompt}"
    return rules_text


async def generate_cached(model: str, user_prompt: str, cache_name=None,
                          system_instruction: str = "", temperature: float = None,
                          response_schema = None, response_mime_type: str = None,
                          thinking_budget: int = None, role: str = "other", on_blocked=None,
                          api_key: str = None, meta: dict = None,
                          request_rules: Optional[str] = None,
                          on_cache_invalidated: Optional[Callable[[str], Any]] = None) -> str:
    """``api_key``: use this key instead of the configured one. ``meta``: filled with ``model_version`` (the
    model that answered, which tells what an alias points to) and ``thinking`` (the budget sent, or None)."""
    from google.genai import types
    from utils.gemini_safety import describe_block, safety_settings
    from utils.gemini_models import is_stale_cache_error, relax_rejected_config, safety_refused, thinking_config

    client = _get_client(api_key)

    effective_model = model
    if cache_name:
        try:
            from utils.cache_manager import get_cache_bound_model
            bound_model = get_cache_bound_model(cache_name)
            if bound_model:
                effective_model = bound_model
        except Exception:
            pass

    # Merge configs
    # Sampling the caller does not set is left to the model (Google's defaults).
    kwargs = {} if temperature is None else {"temperature": temperature}
    effective_prompt = user_prompt
    if cache_name:
        kwargs["cached_content"] = cache_name
        if request_rules and request_rules.strip():
            effective_prompt = _inject_request_rules(user_prompt, request_rules)
    else:
        kwargs["system_instruction"] = system_instruction or None

    if response_mime_type:
        kwargs["response_mime_type"] = response_mime_type
    if response_schema:
        kwargs["response_schema"] = response_schema

    # Thinking budget (D2): 0 disables thinking where the model allows it; None = model default.
    thinking = thinking_config(effective_model, thinking_budget)
    if thinking is not None:
        kwargs["thinking_config"] = thinking

    settings = None if safety_refused(effective_model) else safety_settings()
    if settings:
        kwargs["safety_settings"] = settings

    cfg = types.GenerateContentConfig(**kwargs)

    from utils.api_call_wrapper import rate_limited_call
    from utils.rate_limiter import per_model_rate_limiter

    async def _do_call():
        return await asyncio.to_thread(
            client.models.generate_content, model=effective_model, contents=effective_prompt, config=cfg
        )

    # A model that refuses a setting Omnisub adds (an alias that moved to a newer model, a model that only works
    # in thinking mode) is asked again without it: first without the thinking setting, then without the safety
    # thresholds. Each refusal is remembered for the model.
    # If an explicit CachedContent handle expired or vanished remotely (404 NOT_FOUND or 400 INVALID_ARGUMENT),
    # drop cached_content, restore system_instruction, notify the caller, and retry once uncached.
    cache_fallback_used = False
    for attempt in range(4):
        limiter = per_model_rate_limiter.get_limiter(effective_model)
        try:
            resp = await rate_limited_call(_do_call, rate_limiter=limiter)
            break
        except Exception as exc:
            stale_name = getattr(cfg, "cached_content", None)
            if stale_name and not cache_fallback_used and is_stale_cache_error(exc):
                cache_fallback_used = True
                logger.warning(
                    f"Gemini context cache '{stale_name}' expired or missing ({str(exc)[:160]}); "
                    f"retrying once uncached."
                )
                cfg.cached_content = None
                cfg.system_instruction = system_instruction or None
                effective_prompt = user_prompt
                effective_model = model
                if meta is not None:
                    meta["cache_invalidated"] = stale_name
                if on_cache_invalidated:
                    try:
                        cb_res = on_cache_invalidated(stale_name)
                        if inspect.isawaitable(cb_res):
                            await cb_res
                    except Exception as cb_err:
                        logger.debug(f"on_cache_invalidated callback error: {cb_err}")
                continue
            if attempt == 3 or not relax_rejected_config(effective_model, cfg, exc):
                raise

    # Telemetry (D8) — never let it break the call.
    try:
        from utils.telemetry import extract_usage, record_usage
        record_usage(model, role, extract_usage(resp))
    except Exception:
        pass

    model_version = getattr(resp, "model_version", None)
    if model_version:
        try:
            from utils.cache_manager import record_model_alias_version
            record_model_alias_version(model, model_version)
        except Exception:
            pass

    if meta is not None:
        meta["model_version"] = model_version
        meta["thinking"] = cfg.thinking_config.thinking_budget if cfg.thinking_config is not None else None
    text = getattr(resp, "text", "") or ""
    if not text.strip():
        reason = describe_block(resp)
        if reason:
            logger.warning(f"Gemini ({model}, {role}) answered without text: {reason}")
            if on_blocked:
                on_blocked(reason)
    return text
