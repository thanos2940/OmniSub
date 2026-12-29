import inspect
import asyncio
import logging
import random
import time
from typing import Any, Callable, Awaitable, Optional
import google.api_core.exceptions
import re

logger = logging.getLogger(__name__)


def parse_retry_after(exception: Exception) -> float:
    """
    Attempt to extract retry-after time from Gemini exception message, details, or headers.
    """
    parts = [str(exception)]
    if hasattr(exception, "message") and exception.message:
        parts.append(str(exception.message))
    if hasattr(exception, "details") and callable(exception.details):
        try:
            parts.append(str(exception.details()))
        except Exception:
            pass
    if hasattr(exception, "args"):
        for arg in exception.args:
            if isinstance(arg, (str, dict)):
                parts.append(str(arg))

    message = " ".join(parts)

    # 1. "retry after X seconds" or "retry after X s"
    match = re.search(r"retry[-_\s]after\s*[:=]?\s*(\d+\.?\d*)\s*(?:seconds?|s)?", message, re.IGNORECASE)
    if match:
        return float(match.group(1))

    # 2. "retryDelay': 'Xs'" or "retry_delay"
    match_delay = re.search(r"retry_?delay['\"]?\s*[:=]\s*['\"]?(\d+\.?\d*)s?['\"]?", message, re.IGNORECASE)
    if match_delay:
        return float(match_delay.group(1))

    # 3. "retry in X seconds" or "retry in Xs"
    match_retry_in = re.search(r"retry\s+in\s+(\d+\.?\d*)\s*(?:seconds?|s)?", message, re.IGNORECASE)
    if match_retry_in:
        return float(match_retry_in.group(1))

    # 4. "quota reset in X seconds"
    match_reset = re.search(r"reset\s+in\s+(\d+\.?\d*)\s*(?:seconds?|s)?", message, re.IGNORECASE)
    if match_reset:
        return float(match_reset.group(1))

    # Default to 60s if we know it's a rate limit but can't find a time
    return 60.0


def is_daily_quota_error(exception: Exception) -> bool:
    """True if a 429/RESOURCE_EXHAUSTED is a *per-day* quota exhaustion.

    Detection is response-driven: Gemini tags the violated quota in the error
    body, e.g. quotaId ``GenerateRequestsPerDayPerProjectPerModel`` or a
    "per day" phrasing. We match those markers rather than counting requests
    ourselves. A plain per-minute 429 returns False (handled as backoff).
    """
    parts = [str(exception).lower()]
    if hasattr(exception, "message") and exception.message:
        parts.append(str(exception.message).lower())
    if hasattr(exception, "details") and callable(exception.details):
        try:
            parts.append(str(exception.details()).lower())
        except Exception:
            pass
    if hasattr(exception, "args"):
        for arg in exception.args:
            if isinstance(arg, (str, dict)):
                parts.append(str(arg).lower())

    msg = " ".join(parts)

    # Exact daily quotaId metric markers always indicate daily quota exhaustion
    definite_daily_metric_markers = (
        "generaterequestsperday",
        "requestsperday",
        "perdayperproject",
        "generaterequestsperdayperprojectpermodel",
    )
    if any(m in msg for m in definite_daily_metric_markers):
        return True

    # If the message explicitly mentions per-minute or token-per-minute limits,
    # it is a short-term throttle, not a daily quota exhaustion.
    per_minute_markers = (
        "perminute",
        "per minute",
        "per-minute",
        "requestsperminute",
        "queries per minute",
        "requests per minute",
        "tokens per minute",
        "tokensperminute",
        "tpm",
        "rpm",
        "generaterequestsperminute",
    )
    if any(m in msg for m in per_minute_markers):
        return False

    # quotaId/metric markers (e.g. "...perdayperprojectpermodel", "requests per day")
    daily_markers = (
        "perday",          # PerDay quota id, whitespace-stripped json
        "per day",
        "per-day",
        "requestsperday",
        "requests per day",
        "limit: 500",      # legacy free-tier daily ceiling phrasing
        "daily limit",
        "daily quota",
        "exhausted your daily",
        "free tier limit",
        "tomorrow",
        "daily request limit",
    )
    return any(m in msg for m in daily_markers)


def _limiter_is_backing_off(rate_limiter: Any) -> bool:
    """Return True when the limiter actively tracks and enforces a backoff window."""
    get_stats = getattr(rate_limiter, "get_stats", None)
    if not callable(get_stats):
        return False
    stats = get_stats()
    return isinstance(stats, dict) and bool(stats.get("is_backing_off"))


def _report_rate_limit(rate_limiter: Any, delay: float, observed_epoch: Optional[int]) -> None:
    """Invoke ``rate_limiter.report_rate_limit`` passing ``observed_epoch`` when supported."""
    report_fn = getattr(rate_limiter, "report_rate_limit", None)
    if not callable(report_fn):
        return
    if observed_epoch is not None:
        try:
            params = inspect.signature(report_fn).parameters
            accepts_epoch = "observed_epoch" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            accepts_epoch = False
        if accepts_epoch:
            report_fn(delay, observed_epoch=observed_epoch)
            return
    report_fn(delay)


def _jittered_retry_delay(
    base_delay: float,
    attempt: int,
    max_delay: float,
    retry_after: Optional[float] = None,
) -> float:
    """Compute exponential backoff delay with bounded positive random jitter.

    When ``retry_after`` is provided, the returned delay is guaranteed never to
    drop below ``retry_after``.
    """
    exp_delay = min(base_delay * (2 ** attempt), max_delay)
    floor = max(exp_delay, retry_after) if retry_after is not None else exp_delay
    jitter_span = min(max(floor * 0.25, 0.0), 5.0)
    jitter = random.uniform(0.0, jitter_span) if jitter_span > 0.0 else 0.0
    return floor + jitter


def _resolve_inflight_model_and_rpm(
    rate_limiter: Any,
    explicit_model_name: Optional[str] = None,
) -> tuple[str, Optional[int]]:
    """Resolve the active model key and optional RPM from explicit args or rate_limiter."""
    resolved_model = explicit_model_name
    if not resolved_model:
        resolved_model = getattr(rate_limiter, "model_name", None)
        if not resolved_model:
            current = getattr(rate_limiter, "current_limiter", None)
            if current is not None:
                resolved_model = getattr(current, "model_name", None)
    if not resolved_model:
        try:
            from utils.rate_limiter import active_model_var
            resolved_model = active_model_var.get()
        except Exception:
            resolved_model = None
    model_key = str(resolved_model or "default")

    rpm = getattr(rate_limiter, "requests_per_minute", None)
    if rpm is not None:
        try:
            rpm = int(rpm)
        except (TypeError, ValueError):
            rpm = None
    return model_key, rpm


async def rate_limited_call(
    coro_factory: Callable[[], Awaitable[Any]],
    rate_limiter: Any,
    max_retries: int = 3,
    base_delay: float = 2.0,
    max_delay: float = 60.0,
    model_name: Optional[str] = None,
    enforce_inflight_cap: bool = True,
) -> Any:
    """
    Wraps an API call with proactive throttling, per-model in-flight concurrency
    capping, and reactive backoff.
    """
    last_exception = None

    for attempt in range(max_retries + 1):
        acquired = rate_limiter.acquire()
        if inspect.isawaitable(acquired):
            await acquired

        observed_epoch = getattr(rate_limiter, "_backoff_epoch", None)

        inflight_sem = None
        if enforce_inflight_cap:
            from utils.rate_limiter import NoOpRateLimiter
            _is_local_bypass = isinstance(rate_limiter, NoOpRateLimiter)
            if not _is_local_bypass:
                get_stats = getattr(rate_limiter, "get_stats", None)
                if callable(get_stats):
                    try:
                        _stats = get_stats()
                        if isinstance(_stats, dict) and _stats.get("local"):
                            _is_local_bypass = True
                    except Exception:
                        pass
            if not _is_local_bypass:
                resolved_model, resolved_rpm = _resolve_inflight_model_and_rpm(
                    rate_limiter,
                    explicit_model_name=model_name,
                )
                if not str(resolved_model).lower().startswith(("local", "ollama", "lmstudio", "vllm")):
                    from utils.concurrency_controller import get_model_inflight_semaphore
                    inflight_sem = get_model_inflight_semaphore(resolved_model, rpm=resolved_rpm)
                    await inflight_sem.acquire()

        try:
            try:
                res_or_coro = coro_factory()
                if inspect.isawaitable(res_or_coro):
                    res = await res_or_coro
                else:
                    res = res_or_coro
            finally:
                if inflight_sem is not None:
                    inflight_sem.release()

            if hasattr(rate_limiter, "clear_daily_exhausted_latch"):
                rate_limiter.clear_daily_exhausted_latch()
            elif hasattr(rate_limiter, "clear_daily_limit"):
                rate_limiter.clear_daily_limit()
            report_success = getattr(rate_limiter, "report_success", None)
            if callable(report_success):
                report_success()
            return res

        except (google.api_core.exceptions.ResourceExhausted,
                google.api_core.exceptions.TooManyRequests) as e:
            last_exception = e
            retry_after = parse_retry_after(e)

            # Authoritative daily-quota signal straight from the API response:
            # latch the daily limit and stop instead of burning retries.
            if is_daily_quota_error(e):
                logger.error("Daily API quota exceeded (detected from 429 response). Halting model for the day.")
                reset_ts = time.time() + retry_after if retry_after > 60.0 else None
                rate_limiter.trigger_daily_limit(reset_time=reset_ts)
                from utils.rate_limiter import DailyLimitExhausted
                reset_time = getattr(rate_limiter, "_daily_reset", None)
                raise DailyLimitExhausted(getattr(rate_limiter, "_daily_count", 0), getattr(rate_limiter, "daily_limit", 0), reset_time)

            # Exponential backoff, ensuring we wait at least as long as the API suggested
            delay = max(min(base_delay * (2 ** attempt), max_delay), retry_after)
            logger.warning(f"Rate limit hit (429). Attempt {attempt + 1}/{max_retries + 1}. Retrying after {delay}s.")
            _report_rate_limit(rate_limiter, delay, observed_epoch)

            if attempt == max_retries:
                logger.error("Max retries reached for rate limit.")
                raise

            if not _limiter_is_backing_off(rate_limiter):
                await asyncio.sleep(_jittered_retry_delay(base_delay, attempt, max_delay, retry_after=retry_after))

        except (google.api_core.exceptions.ServiceUnavailable,
                google.api_core.exceptions.DeadlineExceeded) as e:
            # Transient 503 or 504 errors
            last_exception = e
            delay = min(base_delay * (2 ** attempt), max_delay)
            logger.warning(f"Transient error ({type(e).__name__}). Attempt {attempt + 1}/{max_retries + 1}. Retrying after {delay}s.")
            _report_rate_limit(rate_limiter, delay, observed_epoch)

            if attempt == max_retries:
                logger.error(f"Max retries reached for transient error: {e}")
                raise

            if not _limiter_is_backing_off(rate_limiter):
                await asyncio.sleep(_jittered_retry_delay(base_delay, attempt, max_delay))

        except Exception as e:
            # Check for rate limit indicators in the exception type or message
            e_name = type(e).__name__
            msg = str(e).lower()

            is_rate_limit = (
                "ResourceExhausted" in e_name or
                "TooManyRequests" in e_name or
                "429" in msg or
                "resource_exhausted" in msg or
                "quota exceeded" in msg
            )

            if is_rate_limit:
                last_exception = e
                retry_after = parse_retry_after(e)

                # Critical: Detect if this is a DAILY limit hit (response-driven)
                if is_daily_quota_error(e):
                    logger.error("Daily API quota exceeded. Triggering global halt.")
                    reset_ts = time.time() + retry_after if retry_after > 60.0 else None
                    rate_limiter.trigger_daily_limit(reset_time=reset_ts)
                    from utils.rate_limiter import DailyLimitExhausted
                    reset_time = getattr(rate_limiter, "_daily_reset", None)
                    raise DailyLimitExhausted(getattr(rate_limiter, "_daily_count", 0), getattr(rate_limiter, "daily_limit", 0), reset_time)

                delay = max(min(base_delay * (2 ** attempt), max_delay), retry_after)
                logger.warning(f"Throttling (caught as {e_name}). Attempt {attempt + 1}/{max_retries + 1}. Retrying...")
                _report_rate_limit(rate_limiter, delay, observed_epoch)

                if attempt == max_retries:
                    raise

                if not _limiter_is_backing_off(rate_limiter):
                    await asyncio.sleep(_jittered_retry_delay(base_delay, attempt, max_delay, retry_after=retry_after))
                continue

            # The google-genai SDK raises its own ServerError (with .code) instead of the
            # api_core exceptions above: a 502/503/504 ("model is experiencing high demand")
            # is just as transient.
            if getattr(e, "code", None) in (502, 503, 504) or "UNAVAILABLE" in str(e):
                last_exception = e
                delay = min(base_delay * (2 ** attempt), max_delay)
                logger.warning(f"Transient error ({e_name} {getattr(e, 'code', '')}). "
                               f"Attempt {attempt + 1}/{max_retries + 1}. Retrying after {delay}s.")
                _report_rate_limit(rate_limiter, delay, observed_epoch)
                if attempt == max_retries:
                    logger.error(f"Max retries reached for transient error: {e}")
                    raise
                if not _limiter_is_backing_off(rate_limiter):
                    await asyncio.sleep(_jittered_retry_delay(base_delay, attempt, max_delay))
                continue

            # Other errors (400, 401, 500 etc) should fail immediately
            from utils.gemini_models import is_recoverable_config_400
            if is_recoverable_config_400(e):
                logger.debug(f"Recoverable config 400 in rate_limited_call: {e_name}: {e}")
            else:
                logger.error(f"Non-retryable error in rate_limited_call: {e_name}: {e}")
            raise

    if last_exception:
        raise last_exception


def rate_limited_call_sync(
    func: Callable[[], Any],
    rate_limiter: Any,
    max_retries: int = 3,
    base_delay: float = 2.0,
    max_delay: float = 60.0,
) -> Any:
    """
    Synchronous counterpart to rate_limited_call with proactive throttling and reactive backoff.
    """
    last_exception = None

    for attempt in range(max_retries + 1):
        rate_limiter.acquire_sync()

        observed_epoch = getattr(rate_limiter, "_backoff_epoch", None)

        try:
            res = func()
            if hasattr(rate_limiter, "clear_daily_exhausted_latch"):
                rate_limiter.clear_daily_exhausted_latch()
            elif hasattr(rate_limiter, "clear_daily_limit"):
                rate_limiter.clear_daily_limit()
            report_success = getattr(rate_limiter, "report_success", None)
            if callable(report_success):
                report_success()
            return res

        except (google.api_core.exceptions.ResourceExhausted,
                google.api_core.exceptions.TooManyRequests) as e:
            last_exception = e
            retry_after = parse_retry_after(e)

            if is_daily_quota_error(e):
                logger.error("Daily API quota exceeded (detected from 429 response). Halting model for the day.")
                reset_ts = time.time() + retry_after if retry_after > 60.0 else None
                rate_limiter.trigger_daily_limit(reset_time=reset_ts)
                from utils.rate_limiter import DailyLimitExhausted
                reset_time = getattr(rate_limiter, "_daily_reset", None)
                raise DailyLimitExhausted(getattr(rate_limiter, "_daily_count", 0), getattr(rate_limiter, "daily_limit", 0), reset_time)

            delay = max(min(base_delay * (2 ** attempt), max_delay), retry_after)
            logger.warning(f"Rate limit hit (429). Attempt {attempt + 1}/{max_retries + 1}. Retrying after {delay}s.")
            _report_rate_limit(rate_limiter, delay, observed_epoch)

            if attempt == max_retries:
                logger.error("Max retries reached for rate limit.")
                raise

            if not _limiter_is_backing_off(rate_limiter):
                time.sleep(_jittered_retry_delay(base_delay, attempt, max_delay, retry_after=retry_after))

        except (google.api_core.exceptions.ServiceUnavailable,
                google.api_core.exceptions.DeadlineExceeded) as e:
            last_exception = e
            delay = min(base_delay * (2 ** attempt), max_delay)
            logger.warning(f"Transient error ({type(e).__name__}). Attempt {attempt + 1}/{max_retries + 1}. Retrying after {delay}s.")
            _report_rate_limit(rate_limiter, delay, observed_epoch)

            if attempt == max_retries:
                logger.error(f"Max retries reached for transient error: {e}")
                raise

            if not _limiter_is_backing_off(rate_limiter):
                time.sleep(_jittered_retry_delay(base_delay, attempt, max_delay))

        except Exception as e:
            e_name = type(e).__name__
            msg = str(e).lower()

            is_rate_limit = (
                "ResourceExhausted" in e_name or
                "TooManyRequests" in e_name or
                "429" in msg or
                "resource_exhausted" in msg or
                "quota exceeded" in msg
            )

            if is_rate_limit:
                last_exception = e
                retry_after = parse_retry_after(e)

                if is_daily_quota_error(e):
                    logger.error("Daily API quota exceeded. Triggering global halt.")
                    reset_ts = time.time() + retry_after if retry_after > 60.0 else None
                    rate_limiter.trigger_daily_limit(reset_time=reset_ts)
                    from utils.rate_limiter import DailyLimitExhausted
                    reset_time = getattr(rate_limiter, "_daily_reset", None)
                    raise DailyLimitExhausted(getattr(rate_limiter, "_daily_count", 0), getattr(rate_limiter, "daily_limit", 0), reset_time)

                delay = max(min(base_delay * (2 ** attempt), max_delay), retry_after)
                logger.warning(f"Throttling (caught as {e_name}). Attempt {attempt + 1}/{max_retries + 1}. Retrying...")
                _report_rate_limit(rate_limiter, delay, observed_epoch)

                if attempt == max_retries:
                    raise

                if not _limiter_is_backing_off(rate_limiter):
                    time.sleep(_jittered_retry_delay(base_delay, attempt, max_delay, retry_after=retry_after))
                continue

            if getattr(e, "code", None) in (502, 503, 504) or "UNAVAILABLE" in str(e):
                last_exception = e
                delay = min(base_delay * (2 ** attempt), max_delay)
                logger.warning(f"Transient error ({e_name} {getattr(e, 'code', '')}). "
                               f"Attempt {attempt + 1}/{max_retries + 1}. Retrying after {delay}s.")
                _report_rate_limit(rate_limiter, delay, observed_epoch)
                if attempt == max_retries:
                    logger.error(f"Max retries reached for transient error: {e}")
                    raise
                if not _limiter_is_backing_off(rate_limiter):
                    time.sleep(_jittered_retry_delay(base_delay, attempt, max_delay))
                continue

            from utils.gemini_models import is_recoverable_config_400
            if is_recoverable_config_400(e):
                logger.debug(f"Recoverable config 400 in rate_limited_call_sync: {e_name}: {e}")
            else:
                logger.error(f"Non-retryable error in rate_limited_call_sync: {e_name}: {e}")
            raise

    if last_exception:
        raise last_exception


async def call_with_retry(
    func: Callable[..., Any],
    *args,
    rate_limiter: Any = None,
    max_retries: int = 3,
    base_delay: float = 2.0,
    max_delay: float = 60.0,
    **kwargs,
) -> Any:
    """Universal call wrapper with proactive throttling and reactive backoff.

    Supports both sync and async callable targets.
    """
    if rate_limiter is None:
        from utils.rate_limiter import translation_rate_limiter
        rate_limiter = translation_rate_limiter

    def _coro_factory():
        res = func(*args, **kwargs)
        return res

    return await rate_limited_call(
        _coro_factory,
        rate_limiter=rate_limiter,
        max_retries=max_retries,
        base_delay=base_delay,
        max_delay=max_delay,
    )
