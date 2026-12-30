"""
Cache Manager — Gemini Context Caching for Omnisub

Manages explicit Gemini context caching for translation operations.
Provides fingerprint-based staleness detection to ensure agents always
receive the latest glossary and context guide.

How it works:
1. Before a batch translation starts, we create a CachedContent object
   containing the full system instruction (glossary + context guide).
2. The cache name is stored in project metadata alongside a fingerprint
   (hash of glossary + context_guide).
3. On subsequent batch translations, if the fingerprint matches we reuse
   the cache. If it doesn't (glossary/context was updated), we delete the
   old cache and create a new one.
4. Any endpoint that modifies glossary or context_guide calls
   `invalidate_cache()` to clear the stored cache name.
"""

import asyncio
import copy
import hashlib
import inspect
import json
import logging
import os
import threading
import weakref
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Generator, Iterable, List, Optional, Sequence, Set, Tuple

from google import genai
from google.genai import types as genai_types

logger = logging.getLogger(__name__)

_CACHE_METADATA_KEYS = (
    "context_cache_name",
    "context_cache_fingerprint",
    "context_cache_expiry",
    "context_cache_slots",
)
_LEGACY_CACHE_METADATA_KEYS = (
    "context_cache_name",
    "context_cache_fingerprint",
    "context_cache_expiry",
)

DEFAULT_MAX_CACHE_SLOTS = 8
DEFAULT_MIN_CACHE_TOKENS = 900
PRO_MIN_CACHE_TOKENS = 1800
DEFAULT_API_MIN_CACHE_TOKENS = 1024
PRO_API_MIN_CACHE_TOKENS = 2048
_BORDERLINE_FLOOR_RATIO = 0.75
_MAX_CACHE_HANDLE_MODELS = 512
_MAX_TOKEN_COUNT_CACHE = 512
DEFAULT_CACHE_TTL_SECONDS = 3600
MIN_CACHE_TTL_SECONDS = 60
MAX_CACHE_TTL_SECONDS = 86400
DEFAULT_EXPIRY_MARGIN_SECONDS = 300
TRANSIENT_FAILURE_COOLDOWN_SECONDS = 300
NON_RETRYABLE_COOLDOWN_SECONDS = 86400
REMOTE_DELETE_MAX_WORKERS = 6
REMOTE_DELETE_TIMEOUT_SECONDS = 10.0
_BACKGROUND_DELETE_GRACE_SECONDS = 0.005

_TOKEN_TOO_SMALL_ERROR_MARKERS = (
    "too small",
    "min_total_token_count",
    "minimum token",
    "minimum cacheable",
    "below minimum",
    "too few tokens",
)

_MODEL_UNSUPPORTED_ERROR_MARKERS = (
    "not supported",
    "unsupported",
    "does not support",
    "not enabled for",
    "caching is not enabled",
    "context caching is not",
    "cached content is not",
    "unimplemented",
)

_UNSUPPORTED_MODEL_PREFIXES = (
    "gemma-",
    "gemma",
    "local/",
    "local:",
    "ollama/",
    "ollama:",
)

_NON_RETRYABLE_ERROR_MARKERS = (
    "too small",
    "min_total_token_count",
    "minimum token",
    "minimum cacheable",
    "below minimum",
    "not supported",
    "unsupported",
    "does not support",
    "not enabled for",
    "caching is not enabled",
    "invalid_argument",
    "invalid argument",
    "failed_precondition",
    "unimplemented",
)

_TRANSIENT_ERROR_MARKERS = (
    "429",
    "resource_exhausted",
    "rate limit",
    "quota",
    "503",
    "unavailable",
    "500",
    "internal",
    "deadline_exceeded",
    "timeout",
    "timed out",
    "connection",
)

_unsupported_models_lock = threading.Lock()
_unsupported_cache_models: Set[str] = set()
_alias_version_lock = threading.Lock()
_alias_version_map: Dict[str, str] = {}
_cache_handle_models_lock = threading.Lock()
_cache_handle_models: Dict[str, str] = {}
_disablement_warnings_lock = threading.Lock()
_emitted_disablement_warnings: Set[Tuple[str, str, str]] = set()
_token_count_lock = threading.Lock()
_token_count_cache: Dict[Tuple[str, str], int] = {}
_slot_locks_by_loop: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[Tuple[str, str], asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)
_delete_executor_lock = threading.Lock()
_delete_executor: Optional[ThreadPoolExecutor] = None
_delete_semaphores_by_loop: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = (
    weakref.WeakKeyDictionary()
)
_background_delete_tasks_by_loop: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Set[asyncio.Task]]" = (
    weakref.WeakKeyDictionary()
)


def _get_delete_executor() -> ThreadPoolExecutor:
    """Return a dedicated bounded ThreadPoolExecutor for background remote cache deletes."""
    global _delete_executor
    with _delete_executor_lock:
        if _delete_executor is None:
            _delete_executor = ThreadPoolExecutor(
                max_workers=REMOTE_DELETE_MAX_WORKERS,
                thread_name_prefix="cache-delete",
            )
        return _delete_executor


def _get_delete_semaphore() -> asyncio.Semaphore:
    """Return a per-event-loop Semaphore bounding concurrent remote cache deletes."""
    loop = asyncio.get_running_loop()
    sem = _delete_semaphores_by_loop.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(REMOTE_DELETE_MAX_WORKERS)
        _delete_semaphores_by_loop[loop] = sem
    return sem


def _get_background_delete_tasks() -> Set[asyncio.Task]:
    """Return the set of active background remote delete tasks for the running loop."""
    loop = asyncio.get_running_loop()
    tasks = _background_delete_tasks_by_loop.get(loop)
    if tasks is None:
        tasks = set()
        _background_delete_tasks_by_loop[loop] = tasks
    return tasks


def _consume_future_exception(fut: Any) -> None:
    """Retrieve any exception on a completed future so Python never logs unhandled warnings."""
    try:
        if not fut.cancelled():
            exc = fut.exception()
            if exc is not None:
                logger.debug(f"Background remote cache delete raised: {exc}")
    except Exception:
        pass


def _get_slot_lock(project_key: str, slot_key: str) -> asyncio.Lock:
    """Return an asyncio.Lock scoped to (running_loop, project_key, slot_key)."""
    loop = asyncio.get_running_loop()
    loop_locks = _slot_locks_by_loop.get(loop)
    if loop_locks is None:
        loop_locks = {}
        _slot_locks_by_loop[loop] = loop_locks
    lock_key = (project_key or "", slot_key)
    lock = loop_locks.get(lock_key)
    if lock is None:
        lock = asyncio.Lock()
        loop_locks[lock_key] = lock
    return lock


def _resolve_cache_ttl_seconds(ttl_seconds: Optional[int] = None) -> int:
    """Resolve and clamp context cache TTL to a safe positive integer range."""
    raw_ttl = ttl_seconds
    if raw_ttl is None:
        try:
            from utils import storage
            cfg = storage.load_global_config() or {}
            raw_ttl = cfg.get("context_cache_ttl_seconds")
        except Exception:
            raw_ttl = None
    if raw_ttl is None or isinstance(raw_ttl, bool):
        parsed = DEFAULT_CACHE_TTL_SECONDS
    else:
        try:
            parsed = int(raw_ttl)
        except (TypeError, ValueError):
            parsed = DEFAULT_CACHE_TTL_SECONDS
    return max(MIN_CACHE_TTL_SECONDS, min(MAX_CACHE_TTL_SECONDS, parsed))


def _resolve_expiry_margin_seconds(
    ttl_seconds: int,
    expiry_margin_seconds: Optional[int] = None,
) -> int:
    """Compute expiry safety margin (default 300s), clamped to at most half of TTL."""
    raw_margin = DEFAULT_EXPIRY_MARGIN_SECONDS if expiry_margin_seconds is None else expiry_margin_seconds
    if isinstance(raw_margin, bool):
        margin = DEFAULT_EXPIRY_MARGIN_SECONDS
    else:
        try:
            margin = int(raw_margin)
        except (TypeError, ValueError):
            margin = DEFAULT_EXPIRY_MARGIN_SECONDS
    max_margin = max(0, int(ttl_seconds) // 2)
    return max(0, min(margin, max_margin))


def _normalize_prompt_family(prompt_family: Optional[str]) -> Optional[str]:
    """Normalize optional prompt_family; return None for omitted, blank, or 'default'."""
    family = (prompt_family or "").strip()
    if not family or family == "default":
        return None
    return family


def _make_slot_key(
    model_name: str,
    target_language: str,
    structured: Optional[bool],
    prompt_family: Optional[str] = None,
) -> str:
    """Return a deterministic JSON-safe slot key for (model_name, target_language, structured[, prompt_family])."""
    structured_tag = "none" if structured is None else ("true" if structured else "false")
    base = f"{model_name or ''}::{target_language or ''}::{structured_tag}"
    family = _normalize_prompt_family(prompt_family)
    return f"{base}::{family}" if family else base


def _parse_utc_datetime(raw: Any) -> Optional[datetime]:
    """Parse an ISO-8601 datetime string into a timezone-aware UTC datetime."""
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, TypeError):
        return None


def _normalize_model_key(model_name: Optional[str]) -> str:
    """Normalize a model name for cache-eligibility and refusal-set lookups."""
    key = (model_name or "").strip().lower()
    if key.startswith("models/"):
        key = key[len("models/"):]
    return key


def is_model_cache_supported(model_name: Optional[str]) -> bool:
    """Return True if ``model_name`` is eligible for Gemini explicit context caching."""
    key = _normalize_model_key(model_name)
    if not key:
        return False
    if key.startswith(_UNSUPPORTED_MODEL_PREFIXES):
        return False
    if not key.startswith("gemini-"):
        return False
    resolved_key = get_cached_model_alias_version(key) if key.endswith("-latest") else None
    with _unsupported_models_lock:
        if key in _unsupported_cache_models:
            return False
        if resolved_key and resolved_key in _unsupported_cache_models:
            return False
    return True


def mark_model_cache_unsupported(model_name: Optional[str]) -> None:
    """Record ``model_name`` in the process-level refusal set (independent of metadata invalidation)."""
    key = _normalize_model_key(model_name)
    if not key:
        return
    with _unsupported_models_lock:
        _unsupported_cache_models.add(key)


def clear_unsupported_cache_models() -> None:
    """Clear the process-level unsupported-model refusal set (for tests)."""
    with _unsupported_models_lock:
        _unsupported_cache_models.clear()
    clear_disablement_warnings()


def clear_disablement_warnings() -> None:
    """Clear deduplicated cache disablement warning records (for tests)."""
    with _disablement_warnings_lock:
        _emitted_disablement_warnings.clear()


def clear_model_alias_cache() -> None:
    """Clear in-memory model alias resolution and cache-to-model binding maps (for tests)."""
    with _alias_version_lock:
        _alias_version_map.clear()
    with _cache_handle_models_lock:
        _cache_handle_models.clear()


def clear_token_count_cache() -> None:
    """Clear in-memory borderline token count cache (for tests)."""
    with _token_count_lock:
        _token_count_cache.clear()


def is_unversioned_model_alias(model_name: Optional[str]) -> bool:
    """Return True when ``model_name`` is an unversioned ``-latest`` Gemini alias."""
    key = _normalize_model_key(model_name)
    return bool(key) and key.endswith("-latest")


def record_model_alias_version(alias: Optional[str], model_version: Optional[str]) -> None:
    """Record a concrete versioned model ID observed for an unversioned ``-latest`` alias."""
    alias_key = _normalize_model_key(alias)
    version_key = _normalize_model_key(model_version)
    if not alias_key or not alias_key.endswith("-latest"):
        return
    if not version_key or version_key.endswith("-latest") or version_key == alias_key:
        return
    with _alias_version_lock:
        _alias_version_map[alias_key] = version_key
    with _unsupported_models_lock:
        _unsupported_cache_models.discard(alias_key)
    with _disablement_warnings_lock:
        stale_warnings = [entry for entry in _emitted_disablement_warnings if entry[0] == alias_key]
        for entry in stale_warnings:
            _emitted_disablement_warnings.discard(entry)


def get_cached_model_alias_version(model_name: Optional[str]) -> Optional[str]:
    """Return the cached concrete versioned model ID for a ``-latest`` alias, or None."""
    key = _normalize_model_key(model_name)
    if not key or not key.endswith("-latest"):
        return None
    with _alias_version_lock:
        return _alias_version_map.get(key)


def register_cache_model(cache_name: Optional[str], resolved_model: Optional[str]) -> None:
    """Bind a CachedContent resource name to the concrete model ID it was created for."""
    if not cache_name or not resolved_model:
        return
    model_key = _normalize_model_key(resolved_model)
    if not model_key:
        return
    with _cache_handle_models_lock:
        if len(_cache_handle_models) >= _MAX_CACHE_HANDLE_MODELS and cache_name not in _cache_handle_models:
            # Evict oldest inserted entry to keep memory bounded
            _cache_handle_models.pop(next(iter(_cache_handle_models)), None)
        _cache_handle_models[cache_name] = model_key


def get_cache_bound_model(cache_name: Optional[str]) -> Optional[str]:
    """Return the concrete model ID bound to ``cache_name``, or None if unknown."""
    if not cache_name:
        return None
    with _cache_handle_models_lock:
        return _cache_handle_models.get(cache_name)


def _extract_versioned_model_from_info(alias: str, model_info: Any) -> Optional[str]:
    """Extract a concrete versioned Gemini model ID from a ``client.models.get`` response."""
    alias_key = _normalize_model_key(alias)
    if model_info is None:
        return None
    for attr in ("name", "model_version", "base_model_id"):
        raw = getattr(model_info, attr, None)
        if isinstance(raw, str):
            candidate = _normalize_model_key(raw)
            if candidate and not candidate.endswith("-latest") and candidate != alias_key:
                return candidate
    raw_version = getattr(model_info, "version", None)
    if isinstance(raw_version, str):
        candidate = _normalize_model_key(raw_version)
        if candidate.startswith("gemini-") and not candidate.endswith("-latest") and candidate != alias_key:
            return candidate
    return None


def _resolve_model_alias_remote(alias: str) -> Optional[str]:
    """Resolve an unversioned ``-latest`` alias via ``client.models.get`` and cache the result."""
    if not is_unversioned_model_alias(alias):
        return alias
    cached = get_cached_model_alias_version(alias)
    if cached:
        return cached
    client = _get_client()
    model_info = client.models.get(model=alias)
    resolved = _extract_versioned_model_from_info(alias, model_info)
    if resolved:
        record_model_alias_version(alias, resolved)
        return resolved
    return None


def get_min_cache_tokens(model_name: Optional[str]) -> int:
    """Return a conservative estimated-token floor below Gemini's documented minimum cacheable token count."""
    key = _normalize_model_key(model_name)
    if "pro" in key and "flash" not in key:
        return PRO_MIN_CACHE_TOKENS
    return DEFAULT_MIN_CACHE_TOKENS


def _get_api_min_cache_tokens(model_name: Optional[str]) -> int:
    """Return Gemini's documented minimum cacheable token count for exact token-count checks."""
    key = _normalize_model_key(model_name)
    if "pro" in key and "flash" not in key:
        return PRO_API_MIN_CACHE_TOKENS
    return DEFAULT_API_MIN_CACHE_TOKENS


def _estimate_calibrated_tokens(text: str) -> int:
    """Calibrated local token estimate for structured multilingual instructions when count_tokens is unavailable."""
    if not text:
        return 0
    return max(len(text) // 4, int(len(text) / 3.2))


def _count_remote_tokens(model_name: str, system_instruction: str) -> Optional[int]:
    """Count exact tokens via ``client.models.count_tokens``; returns None if unavailable or non-int."""
    client = _get_client()
    resp = client.models.count_tokens(model=model_name, contents=system_instruction)
    total = getattr(resp, "total_tokens", None)
    if isinstance(total, int) and not isinstance(total, bool) and total > 0:
        return total
    return None


def _is_token_too_small_cache_error(exc: Exception) -> bool:
    """True when a caches.create error indicates the payload is below minimum cacheable token count."""
    msg = str(exc).lower()
    if any(marker in msg for marker in _TRANSIENT_ERROR_MARKERS):
        return False
    return any(marker in msg for marker in _TOKEN_TOO_SMALL_ERROR_MARKERS)


def _is_model_unsupported_cache_error(exc: Exception) -> bool:
    """True when a caches.create error indicates the model itself does not support explicit caching."""
    if _is_token_too_small_cache_error(exc):
        return False
    msg = str(exc).lower()
    if any(marker in msg for marker in _TRANSIENT_ERROR_MARKERS):
        return False
    if any(marker in msg for marker in _MODEL_UNSUPPORTED_ERROR_MARKERS):
        return True
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    return code == 501


def _is_stale_cache_update_error(exc: Exception) -> bool:
    """True when caches.update fails because the remote handle expired or is missing (404/400)."""
    if _is_rate_limit_error(exc):
        return False
    msg = str(exc).lower()
    if any(marker in msg for marker in _TRANSIENT_ERROR_MARKERS):
        return False
    try:
        from utils.gemini_models import is_stale_cache_error
        if is_stale_cache_error(exc):
            return True
    except Exception:
        pass
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if code in (400, 404):
        return True
    return (
        "404" in msg
        or "not_found" in msg
        or "not found" in msg
        or "400" in msg
        or "invalid_argument" in msg
        or "invalid argument" in msg
        or "expired" in msg
    )


def _log_cache_disablement_warning(
    model_name: str,
    slot_key: str,
    fingerprint: str,
    reason: Any,
    *,
    model_unsupported: bool,
) -> None:
    """Emit a deduplicated WARNING when a model is marked unsupported or a slot enters non-retryable cooldown."""
    warn_key = (_normalize_model_key(model_name), slot_key, fingerprint or "")
    with _disablement_warnings_lock:
        if warn_key in _emitted_disablement_warnings:
            return
        _emitted_disablement_warnings.add(warn_key)
    reason_text = str(reason)[:300]
    if model_unsupported:
        logger.warning(
            f"Disabling Gemini context caching for unsupported model '{model_name}' "
            f"(slot: {slot_key}, fingerprint: {fingerprint}): {reason_text}"
        )
    else:
        logger.warning(
            f"Context cache disabled for slot '{slot_key}' on model '{model_name}' "
            f"(fingerprint: {fingerprint}, non-retryable cooldown): {reason_text}"
        )


def _is_non_retryable_cache_error(exc: Exception) -> bool:
    """Classify whether a caches.create failure is non-retryable for the same fingerprint."""
    msg = str(exc).lower()
    if any(marker in msg for marker in _TRANSIENT_ERROR_MARKERS):
        return False
    if any(marker in msg for marker in _NON_RETRYABLE_ERROR_MARKERS):
        return True
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if code in (400, 404, 501):
        return True
    return False


def _is_rate_limit_error(exc: Exception) -> bool:
    """True if an exception indicates a 429 / quota / DailyLimitExhausted error."""
    from utils.rate_limiter import DailyLimitExhausted

    if isinstance(exc, DailyLimitExhausted):
        return True
    e_name = type(exc).__name__
    msg = str(exc).lower()
    return (
        "ResourceExhausted" in e_name
        or "TooManyRequests" in e_name
        or "429" in msg
        or "resource_exhausted" in msg
        or "quota exceeded" in msg
    )


_pinned_cache_names_lock = threading.Lock()
_pinned_cache_names: Counter[str] = Counter()
_deferred_orphan_deletes: Set[str] = set()


def is_cache_pinned(cache_name: Optional[str]) -> bool:
    """Return True if ``cache_name`` is currently pinned by an active in-flight consumer."""
    if not isinstance(cache_name, str) or not cache_name.strip():
        return False
    with _pinned_cache_names_lock:
        return _pinned_cache_names.get(cache_name.strip(), 0) > 0


def _defer_if_pinned(cache_name: Optional[str]) -> bool:
    """If ``cache_name`` is currently pinned, record it for deferred deletion on unpin and return True."""
    if not isinstance(cache_name, str) or not cache_name.strip():
        return False
    cleaned = cache_name.strip()
    with _pinned_cache_names_lock:
        if _pinned_cache_names.get(cleaned, 0) > 0:
            _deferred_orphan_deletes.add(cleaned)
            return True
    return False


def _filter_unpinned_cache_names(cache_names: Sequence[str]) -> List[str]:
    """Return deduped unpinned cache names; defer any currently pinned names until unpin."""
    unique_names = _dedupe_cache_names(cache_names)
    if not unique_names:
        return []
    unpinned: List[str] = []
    with _pinned_cache_names_lock:
        for name in unique_names:
            if _pinned_cache_names.get(name, 0) > 0:
                _deferred_orphan_deletes.add(name)
            else:
                unpinned.append(name)
    return unpinned


def _dispatch_unpinned_deletes(cache_names: Sequence[str]) -> None:
    """Delete newly unpinned deferred orphans (async task when on a running loop, sync otherwise)."""
    unique_names = _dedupe_cache_names(cache_names)
    if not unique_names:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _delete_orphaned_remote_caches(unique_names)
        return
    active_tasks = _get_background_delete_tasks()
    for name in unique_names:
        task = loop.create_task(
            _delete_remote_cache_with_timeout(name, timeout=REMOTE_DELETE_TIMEOUT_SECONDS),
            name=f"cache-delete:{name}",
        )
        active_tasks.add(task)

        def _on_done(done_task: asyncio.Task, _bucket: Set[asyncio.Task] = active_tasks) -> None:
            _bucket.discard(done_task)
            _consume_future_exception(done_task)

        task.add_done_callback(_on_done)


@contextmanager
def pin_cache_names(cache_names: Iterable[Optional[str]]) -> Generator[None, None, None]:
    """Refcounted guard preventing remote deletion of active cache handles while in use.

    Any evicted or overwritten remote cache whose deletion is deferred while pinned is
    automatically cleaned up best-effort once the final pin on that handle is released.
    """
    unique_names = _dedupe_cache_names([n for n in cache_names if isinstance(n, str)])
    if not unique_names:
        yield
        return
    with _pinned_cache_names_lock:
        for name in unique_names:
            _pinned_cache_names[name] += 1
    try:
        yield
    finally:
        released_orphans: List[str] = []
        with _pinned_cache_names_lock:
            for name in unique_names:
                remaining = _pinned_cache_names.get(name, 0) - 1
                if remaining <= 0:
                    _pinned_cache_names.pop(name, None)
                    if name in _deferred_orphan_deletes:
                        _deferred_orphan_deletes.discard(name)
                        released_orphans.append(name)
                else:
                    _pinned_cache_names[name] = remaining
        if released_orphans:
            _dispatch_unpinned_deletes(released_orphans)


def clear_pinned_cache_names() -> None:
    """Clear pinned cache handles and deferred orphan deletes (intended for tests)."""
    with _pinned_cache_names_lock:
        _pinned_cache_names.clear()
        _deferred_orphan_deletes.clear()


def _delete_remote_cache(cache_name: str) -> None:
    """Best-effort delete of a single remote Gemini cached content handle.

    Swallows 404 / already-expired / non-rate-limit errors, but re-raises 429
    and quota errors so ``rate_limited_call`` / ``rate_limited_call_sync`` can
    report backoff and latch daily exhaustion.
    """
    if not cache_name:
        return
    if _defer_if_pinned(cache_name):
        logger.debug(f"Deferring delete of pinned cache: {cache_name}")
        return
    try:
        client = _get_client()
        client.caches.delete(name=cache_name)
        logger.debug(f"Deleted old cache: {cache_name}")
    except Exception as e:
        if _is_rate_limit_error(e):
            raise
        # Cache may have already expired or been deleted — that's fine
        logger.debug(f"Could not delete cache '{cache_name}': {e}")


def _sync_legacy_cache_keys(
    metadata: Dict,
    name: Optional[str],
    fingerprint: Optional[str],
    expiry: Optional[str],
) -> None:
    """Keep legacy single-slot keys synchronized with the active slot."""
    metadata["context_cache_name"] = name
    metadata["context_cache_fingerprint"] = fingerprint
    metadata["context_cache_expiry"] = expiry


def _evict_lru_slots(
    slots: Dict[str, Dict[str, Any]],
    active_key: str,
    max_slots: int,
) -> List[str]:
    """Bound context_cache_slots to max_slots via LRU eviction; return the evicted remote cache names (the
    caller deletes them, in a worker thread on the async path)."""
    cap = max(1, int(max_slots))
    if len(slots) <= cap:
        return []

    candidates = [
        (
            slot.get("last_used") or "" if isinstance(slot, dict) else "",
            idx,
            key,
        )
        for idx, (key, slot) in enumerate(slots.items())
        if key != active_key
    ]
    candidates.sort(key=lambda item: (item[0], item[1]))

    to_evict = len(slots) - cap
    evicted_names: List[str] = []
    for _, _, evict_key in candidates[:to_evict]:
        evicted = slots.pop(evict_key, None)
        if isinstance(evicted, dict) and evicted.get("name"):
            evicted_names.append(evicted["name"])
    return evicted_names


def _get_client(api_key: Optional[str] = None) -> genai.Client:
    """Return a shared thread-safe genai.Client keyed by sha256 of api_key."""
    from utils.gemini_clients import shared_client

    effective_key = api_key or os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY") or ""
    key_hash = hashlib.sha256(effective_key.encode("utf-8")).hexdigest()
    # Key by ("genai", sha256(api_key), genai.Client) so monkeypatched test clients never collide.
    return shared_client(
        lambda: genai.Client(api_key=effective_key) if effective_key else genai.Client(),
        "genai",
        key_hash,
        genai.Client,
    )


def clear_client_cache() -> None:
    """Clear the cached genai.Client instances (for tests)."""
    from utils.gemini_clients import clear_shared_clients

    clear_shared_clients()


def glossary_term_sort_key(term: Dict[str, Any]) -> Tuple[str, str, str]:
    """Deterministic sort key for glossary entries matching rendered table order."""
    return (
        str(term.get("term") or ""),
        str(term.get("sense") or "").strip(),
        str(term.get("translation") or ""),
    )


_GLOSSARY_PROVENANCE_KEYS = frozenset(
    {"inherited", "is_override", "upstream_modified", "inherited_from", "parent_term"}
)


def compute_fingerprint(
    glossary: Dict,
    context_guide: str,
    model_name: str = "",
    target_language: str = "",
    structured: Optional[bool] = None,
    japanese_work: Optional[bool] = None,
    system_instruction: Optional[str] = None,
    formality_preference: str = "",
    custom_instructions: str = "",
) -> str:
    """
    Compute a deterministic hash of glossary + context guide (+ optional model/language/structured/japanese_work/system_instruction).
    
    Used to detect when cached content is stale and needs recreation.
    Changes to glossary terms, context guide text, model, target language,
    structured mode, Japanese work origin, or system_instruction text will produce a different fingerprint.
    """
    # Strip resolution-only provenance keys before sorting and hashing so raw
    # and resolved metadata for equivalent semantic glossaries hash identically.
    raw_terms = (glossary.get("terms") or []) if isinstance(glossary, dict) else []
    canonical_terms = [
        {k: v for k, v in term.items() if k not in _GLOSSARY_PROVENANCE_KEYS}
        if isinstance(term, dict)
        else term
        for term in raw_terms
    ]
    # Sort terms by (term, sense, translation) for deterministic ordering matching rendered rows
    terms = sorted(
        canonical_terms,
        key=glossary_term_sort_key,
    )
    data = {"terms": terms, "context_guide": context_guide}
    if model_name:
        data["model_name"] = model_name
    if target_language:
        data["target_language"] = target_language
    if structured is not None:
        data["structured"] = bool(structured)
    if japanese_work:
        data["japanese_work"] = True
    # Only when set, so projects without either keep the fingerprints of their existing caches.
    if formality_preference and formality_preference != "auto":
        data["formality_preference"] = formality_preference
    if custom_instructions:
        data["custom_instructions"] = custom_instructions
    if system_instruction:
        data["system_instruction_sha256"] = hashlib.sha256(system_instruction.encode("utf-8")).hexdigest()
    payload = json.dumps(data, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def extract_and_clear_cache_metadata(metadata: Dict) -> List[str]:
    """
    Extract deduplicated remote cache names from context_cache_slots and legacy
    context_cache_name, then clear all cache metadata fields in memory.

    Does NOT perform any remote Gemini delete RPCs or disk I/O.
    """
    if not isinstance(metadata, dict):
        return []

    cache_names: List[str] = []
    seen: Set[str] = set()

    slots = metadata.get("context_cache_slots")
    if isinstance(slots, dict):
        for slot in slots.values():
            if isinstance(slot, dict):
                name = slot.get("name")
                if name and name not in seen:
                    seen.add(name)
                    cache_names.append(name)

    legacy_name = metadata.get("context_cache_name")
    if legacy_name and legacy_name not in seen:
        seen.add(legacy_name)
        cache_names.append(legacy_name)

    _sync_legacy_cache_keys(metadata, None, None, None)
    metadata["context_cache_slots"] = {}
    return cache_names


def _dedupe_cache_names(cache_names: Sequence[str]) -> List[str]:
    seen: Set[str] = set()
    unique: List[str] = []
    for name in cache_names:
        if name and name not in seen:
            seen.add(name)
            unique.append(name)
    return unique


async def _delete_remote_cache_with_timeout(
    cache_name: str,
    *,
    timeout: float = REMOTE_DELETE_TIMEOUT_SECONDS,
) -> None:
    """Run a single best-effort remote delete in the bounded delete pool with a timeout."""
    sem = _get_delete_semaphore()
    loop = asyncio.get_running_loop()
    executor = _get_delete_executor()
    async with sem:
        fut = loop.run_in_executor(executor, _delete_remote_cache, cache_name)
        fut.add_done_callback(_consume_future_exception)
        try:
            await asyncio.wait_for(asyncio.shield(fut), timeout=timeout)
        except asyncio.TimeoutError:
            logger.debug(f"Timed out deleting remote cache '{cache_name}' after {timeout:.1f}s")
        except asyncio.CancelledError:
            logger.debug(f"Cancelled remote cache delete task for '{cache_name}'")
            raise
        except Exception as e:
            logger.debug(f"Background delete failed for '{cache_name}': {e}")


async def _schedule_remote_cache_deletes(
    cache_names: Sequence[str],
    *,
    timeout: Optional[float] = None,
    grace_seconds: Optional[float] = None,
) -> List[asyncio.Task]:
    """
    Dispatch remote cache deletes to bounded background tasks on the running event loop.

    Performs a short non-blocking wait (default 15ms) so fast deletes complete before
    returning while slow RPCs continue in the background without blocking the caller or
    stalling the event loop.
    """
    unique_names = _filter_unpinned_cache_names(cache_names)
    if not unique_names:
        return []

    effective_timeout = REMOTE_DELETE_TIMEOUT_SECONDS if timeout is None else float(timeout)
    effective_grace = _BACKGROUND_DELETE_GRACE_SECONDS if grace_seconds is None else float(grace_seconds)
    active_tasks = _get_background_delete_tasks()
    created_tasks: List[asyncio.Task] = []

    for name in unique_names:
        task = asyncio.create_task(
            _delete_remote_cache_with_timeout(name, timeout=effective_timeout),
            name=f"cache-delete:{name}",
        )
        active_tasks.add(task)

        def _on_done(done_task: asyncio.Task, _bucket: Set[asyncio.Task] = active_tasks) -> None:
            _bucket.discard(done_task)
            _consume_future_exception(done_task)

        task.add_done_callback(_on_done)
        created_tasks.append(task)

    if effective_grace > 0:
        await asyncio.wait(created_tasks, timeout=effective_grace)

    return created_tasks


async def drain_background_cache_deletes(
    timeout: float = 5.0,
    *,
    shutdown_executor: bool = False,
) -> None:
    """
    Wait up to ``timeout`` seconds for in-flight background remote cache delete tasks
    on the current event loop, cancelling any stragglers cleanly.
    """
    global _delete_executor
    loop = asyncio.get_running_loop()
    tasks = list(_background_delete_tasks_by_loop.get(loop) or ())
    if tasks:
        _, pending = await asyncio.wait(tasks, timeout=max(0.0, float(timeout)))
        if pending:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    if shutdown_executor:
        with _delete_executor_lock:
            executor = _delete_executor
            _delete_executor = None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)


def invalidate_cache(metadata: Dict) -> Dict:
    """
    Clear all cached content references from project metadata.
    
    Call this whenever glossary or context_guide is modified.
    Deletes every remote cache tracked in context_cache_slots as well as any
    legacy context_cache_name, then clears all cache metadata fields.
    Returns the updated metadata dict (caller must save it).
    """
    cache_names = extract_and_clear_cache_metadata(metadata)
    for cache_name in cache_names:
        try:
            _delete_remote_cache(cache_name)
        except Exception as e:
            logger.debug(f"Could not delete cache '{cache_name}' during invalidation: {e}")
    return metadata


async def invalidate_cache_async(metadata: Dict) -> Dict:
    """
    Async version of invalidate_cache: clears cache metadata in memory immediately and
    dispatches remote Gemini cache deletes to the bounded background worker pool.
    """
    cache_names = extract_and_clear_cache_metadata(metadata)
    await _schedule_remote_cache_deletes(cache_names)
    return metadata


def invalidate_cache_slot(
    metadata: Dict,
    model_name: str,
    target_language: Optional[str] = None,
    structured: Optional[bool] = None,
    stale_cache_name: Optional[str] = None,
    prompt_family: Optional[str] = None,
) -> Dict:
    """
    Clear a single expired or missing cache handle from metadata without recording
    a negative-cache cooldown (expiry is normal lifecycle churn, not model refusal).
    """
    if not isinstance(metadata, dict):
        return metadata

    effective_target_language = (
        target_language if target_language is not None else metadata.get("target_language", "")
    )
    slot_key = _make_slot_key(
        model_name,
        effective_target_language,
        structured,
        prompt_family=prompt_family,
    )

    slots = metadata.get("context_cache_slots")
    if isinstance(slots, dict):
        slot = slots.get(slot_key)
        if isinstance(slot, dict) and (stale_cache_name is None or slot.get("name") == stale_cache_name):
            slot["name"] = None
            slot["expiry"] = None
        if stale_cache_name:
            for other_slot in slots.values():
                if isinstance(other_slot, dict) and other_slot.get("name") == stale_cache_name:
                    other_slot["name"] = None
                    other_slot["expiry"] = None

    if stale_cache_name is None or metadata.get("context_cache_name") == stale_cache_name:
        metadata["context_cache_name"] = None
        metadata["context_cache_expiry"] = None

    return metadata


def _clear_project_cache_local(project_name: str) -> Tuple[Optional[Dict], List[str]]:
    """
    Load project.json, clear context_cache_* fields, and save project.json under
    storage.get_project_lock(project_name). Releases the lock before returning
    the extracted remote cache names.
    """
    from utils import storage

    with storage.get_project_lock(project_name):
        metadata = storage.load_project_metadata(project_name)
        if not metadata:
            return None, []
        cache_names = extract_and_clear_cache_metadata(metadata)
        storage.save_project_metadata(project_name, metadata)
        return metadata, cache_names


def _clear_projects_cache_local(project_names: Sequence[str]) -> Tuple[List[str], List[str]]:
    """
    Clear and persist cache metadata for multiple projects sequentially, holding each
    project's lock only across its own load + clear + save.
    Returns (invalidated_project_names, deduplicated_cache_names).
    """
    invalidated: List[str] = []
    all_cache_names: List[str] = []
    for proj_name in project_names:
        if not proj_name:
            continue
        meta, names = _clear_project_cache_local(proj_name)
        if meta is not None:
            invalidated.append(proj_name)
            all_cache_names.extend(names)
    return invalidated, _dedupe_cache_names(all_cache_names)


def invalidate_project_cache(project_name: str) -> Optional[Dict]:
    """
    Clear context_cache_* fields and persist project.json atomically under
    storage.get_project_lock(project_name), release the lock, and then delete
    all extracted remote caches.
    """
    metadata, cache_names = _clear_project_cache_local(project_name)
    if metadata is None:
        return None
    for cache_name in cache_names:
        try:
            _delete_remote_cache(cache_name)
        except Exception as e:
            logger.debug(f"Could not delete cache '{cache_name}' during invalidation: {e}")
    return metadata


async def invalidate_project_cache_async(project_name: str) -> Optional[Dict]:
    """
    Async version of invalidate_project_cache: runs project_lock + disk I/O off the
    event loop via asyncio.to_thread, releases project_lock immediately after saving,
    and dispatches remote deletes to the bounded background worker pool.
    """
    metadata, cache_names = await asyncio.to_thread(_clear_project_cache_local, project_name)
    if metadata is None:
        return None
    await _schedule_remote_cache_deletes(cache_names)
    return metadata


def _clear_project_tree_local(
    project_name: str,
    *,
    include_root: bool,
) -> Tuple[List[str], List[str]]:
    """
    Clear cache metadata for the root project (when include_root is True) and all
    descendant projects in a single worker-thread call, holding each project's lock
    only across its own load + clear + save.
    Returns (invalidated_descendant_names, deduplicated_cache_names).
    """
    from utils import storage

    cache_names: List[str] = []
    if include_root:
        _, root_names = _clear_project_cache_local(project_name)
        cache_names.extend(root_names)

    raw_descendants = storage.get_descendant_projects(project_name)
    descendant_names: List[str] = []
    for desc in raw_descendants or ():
        desc_name = desc.get("name") if isinstance(desc, dict) else desc
        if desc_name:
            descendant_names.append(desc_name)

    invalidated_descendants: List[str] = []
    if descendant_names:
        invalidated_descendants, desc_cache_names = _clear_projects_cache_local(descendant_names)
        cache_names.extend(desc_cache_names)

    return invalidated_descendants, _dedupe_cache_names(cache_names)


async def invalidate_project_tree_async(
    project_name: str,
    *,
    include_root: bool = True,
    root_metadata: Optional[Dict] = None,
) -> List[str]:
    """
    Clear cache metadata for a parent project and all of its descendants off the event
    loop, then enqueue all extracted remote cache names together for bounded parallel
    background deletion.

    If ``root_metadata`` is provided, its cache fields are cleared in memory (for callers
    that are about to persist ``root_metadata`` themselves). Otherwise, when
    ``include_root`` is True, ``project_name`` is also cleared and saved on disk.

    Returns the list of descendant project names that existed and were invalidated.
    """
    cache_names: List[str] = []
    if root_metadata is not None:
        cache_names.extend(extract_and_clear_cache_metadata(root_metadata))

    invalidated_descendants, tree_cache_names = await asyncio.to_thread(
        _clear_project_tree_local,
        project_name,
        include_root=(include_root and root_metadata is None),
    )
    cache_names.extend(tree_cache_names)

    await _schedule_remote_cache_deletes(cache_names)
    return invalidated_descendants


def _slot_is_newer_or_equal(incoming: Any, existing: Any) -> bool:
    """True when ``incoming`` slot metadata is at least as recent as ``existing``."""
    if not isinstance(incoming, dict) or not isinstance(existing, dict):
        return True
    in_ts = _parse_utc_datetime(incoming.get("last_used"))
    ex_ts = _parse_utc_datetime(existing.get("last_used"))
    if in_ts is None or ex_ts is None:
        return True
    return in_ts >= ex_ts


def _merge_and_save_cache_metadata(
    project_name: str,
    cache_metadata: Dict,
    *,
    slot_key: Optional[str] = None,
    max_slots: int = DEFAULT_MAX_CACHE_SLOTS,
) -> Tuple[Optional[Dict], List[str]]:
    """
    Merge context_cache_* keys into fresh disk metadata under the project lock,
    returning ``(merged_metadata, orphaned_remote_cache_names)``.

    Does NOT perform any remote Gemini delete RPCs while holding the project lock.
    """
    if not project_name or not isinstance(cache_metadata, dict):
        return None, []

    from utils import storage

    with storage.get_project_lock(project_name):
        fresh = storage.load_project_metadata(project_name)
        if not fresh:
            return None, []
        merged = dict(fresh)
        changed = False
        candidate_orphans: List[str] = []

        prev_slot_name: Optional[str] = None
        prev_slot_fp: Optional[str] = None
        incoming_slots = cache_metadata.get("context_cache_slots")
        if isinstance(incoming_slots, dict):
            existing_slots = merged.get("context_cache_slots")
            disk_slots = copy.deepcopy(existing_slots) if isinstance(existing_slots, dict) else {}

            if slot_key is not None:
                prev_slot = disk_slots.get(slot_key)
                if isinstance(prev_slot, dict):
                    prev_slot_name = prev_slot.get("name")
                    prev_slot_fp = prev_slot.get("fingerprint")
                if slot_key in incoming_slots:
                    incoming_slot = incoming_slots[slot_key]
                    incoming_slot_name = incoming_slot.get("name") if isinstance(incoming_slot, dict) else None
                    if prev_slot_name and prev_slot_name != incoming_slot_name:
                        candidate_orphans.append(prev_slot_name)
                    disk_slots[slot_key] = copy.deepcopy(incoming_slot)
                candidate_orphans.extend(_evict_lru_slots(disk_slots, active_key=slot_key, max_slots=max_slots))
            else:
                active_key = ""
                newest_ts: Optional[datetime] = None
                for key, slot_val in incoming_slots.items():
                    if key not in disk_slots or _slot_is_newer_or_equal(slot_val, disk_slots[key]):
                        prev_entry = disk_slots.get(key)
                        prev_name = prev_entry.get("name") if isinstance(prev_entry, dict) else None
                        new_name = slot_val.get("name") if isinstance(slot_val, dict) else None
                        if prev_name and prev_name != new_name:
                            candidate_orphans.append(prev_name)
                        disk_slots[key] = copy.deepcopy(slot_val)
                    ts = _parse_utc_datetime(slot_val.get("last_used")) if isinstance(slot_val, dict) else None
                    if ts is not None and (newest_ts is None or ts >= newest_ts):
                        newest_ts = ts
                        active_key = key
                    elif not active_key:
                        active_key = key
                candidate_orphans.extend(_evict_lru_slots(disk_slots, active_key=active_key, max_slots=max_slots))

            if merged.get("context_cache_slots") != disk_slots:
                merged["context_cache_slots"] = disk_slots
                changed = True

        incoming_legacy_name = cache_metadata.get("context_cache_name")
        allow_legacy_update = True
        if slot_key is not None and "context_cache_name" in cache_metadata and incoming_legacy_name is None:
            # Do not clobber a healthy sibling slot's legacy pointer when invalidating or failing a different slot.
            existing_legacy_name = merged.get("context_cache_name")
            if existing_legacy_name is not None:
                matches_prev_slot = (
                    (prev_slot_name is not None and existing_legacy_name == prev_slot_name)
                    or (prev_slot_fp is not None and merged.get("context_cache_fingerprint") == prev_slot_fp)
                )
                allow_legacy_update = matches_prev_slot

        if allow_legacy_update:
            for key in _LEGACY_CACHE_METADATA_KEYS:
                if key in cache_metadata:
                    incoming_val = copy.deepcopy(cache_metadata[key])
                    if merged.get(key) != incoming_val:
                        merged[key] = incoming_val
                        changed = True

        if changed:
            storage.save_project_metadata(project_name, merged)

        surviving_names: Set[str] = set()
        final_slots = merged.get("context_cache_slots")
        if isinstance(final_slots, dict):
            for slot in final_slots.values():
                if isinstance(slot, dict) and slot.get("name"):
                    surviving_names.add(slot["name"])
        legacy_name = merged.get("context_cache_name")
        if legacy_name:
            surviving_names.add(legacy_name)

        orphaned_names = [
            name for name in _dedupe_cache_names(candidate_orphans)
            if name not in surviving_names
        ]
        return merged, orphaned_names


def _delete_orphaned_remote_caches(cache_names: Sequence[str]) -> None:
    """Best-effort sync delete of orphaned remote caches; swallows all errors (including rate limits)."""
    for name in _filter_unpinned_cache_names(cache_names):
        try:
            _delete_remote_cache(name)
        except Exception as e:
            logger.debug(f"Could not delete orphaned cache '{name}': {e}")


def persist_cache_metadata(
    project_name: str,
    cache_metadata: Dict,
    *,
    slot_key: Optional[str] = None,
    max_slots: int = DEFAULT_MAX_CACHE_SLOTS,
) -> Optional[Dict]:
    """
    Atomically merge context_cache_* keys into fresh disk metadata under the
    project lock so concurrent glossary/context edits and sibling cache slots
    are never overwritten.

    When ``slot_key`` is provided, only that slot entry is merged into disk's
    ``context_cache_slots`` map; otherwise each incoming slot key is merged
    individually. LRU eviction enforces ``max_slots`` (default ``DEFAULT_MAX_CACHE_SLOTS``).
    Any evicted or overwritten remote cache handles are deleted best-effort after
    releasing the project lock.
    """
    merged, orphaned_names = _merge_and_save_cache_metadata(
        project_name,
        cache_metadata,
        slot_key=slot_key,
        max_slots=max_slots,
    )
    if orphaned_names:
        _delete_orphaned_remote_caches(orphaned_names)
    return merged


async def persist_cache_metadata_async(
    project_name: str,
    cache_metadata: Dict,
    *,
    slot_key: Optional[str] = None,
    max_slots: int = DEFAULT_MAX_CACHE_SLOTS,
) -> Optional[Dict]:
    """
    Async wrapper around persist_cache_metadata that offloads the project lock
    and disk I/O to a worker thread so the asyncio event loop is never blocked,
    then schedules best-effort background deletion of evicted/overwritten remote caches.
    """
    cache_snapshot = copy.deepcopy(cache_metadata) if isinstance(cache_metadata, dict) else cache_metadata
    merged, orphaned_names = await asyncio.to_thread(
        _merge_and_save_cache_metadata,
        project_name,
        cache_snapshot,
        slot_key=slot_key,
        max_slots=max_slots,
    )
    if orphaned_names:
        await _schedule_remote_cache_deletes(orphaned_names)
    return merged


def _touch_slot(slots: Dict[str, Dict[str, Any]], slot_key: str, slot: Dict[str, Any], now_iso: str) -> None:
    """Mark a slot as just used and move it to the most-recently-used end."""
    slot["last_used"] = now_iso
    slots.pop(slot_key, None)
    slots[slot_key] = slot


# The steps get_or_create_cache and get_or_create_cache_async share. The generator holds every rule (slots,
# legacy migration, negative-cache cooldowns, LRU eviction, sliding-window TTL renewal); what talks to Gemini
# is yielded as a request, which the sync driver runs through rate_limited_call_sync and the async driver
# runs through rate_limited_call (off the event loop):
#   ("get", name)            -> client.caches.get(name=name); a failure is thrown back into the generator
#   ("update", name)         -> client.caches.update(name=name, ttl=...); updated cache sent back, failure thrown
#   ("delete", name)         -> best-effort remote delete (rate-limited); DailyLimitExhausted is thrown back
#   ("count_tokens", model)  -> client.models.count_tokens(...); int total_tokens sent back, failure thrown
#   ("create", None)         -> client.caches.create(...) (resolving -latest aliases via models.get if needed)
_CacheRequest = Tuple[str, Optional[str]]


def get_active_cache_name(
    metadata: Dict,
    model_name: str,
    target_language: Optional[str] = None,
    structured: Optional[bool] = None,
    ttl_seconds: Optional[int] = None,
    expiry_margin_seconds: Optional[int] = None,
    japanese_work: Optional[bool] = None,
    system_instruction: Optional[str] = None,
    prompt_family: Optional[str] = None,
) -> Optional[str]:
    """Return an existing, fingerprint-matching, non-expiring cache handle from metadata without creating one."""
    if not isinstance(metadata, dict):
        return None
    from utils.translation_rules import resolve_style_preferences
    from utils.work_origin import is_japanese_work
    glossary = metadata.get("glossary", {"terms": []})
    context_guide = metadata.get("context_guide", "")
    effective_target_language = (
        target_language if target_language is not None else metadata.get("target_language", "")
    )
    current_fingerprint = compute_fingerprint(
        glossary,
        context_guide,
        model_name=model_name,
        target_language=effective_target_language,
        structured=structured,
        japanese_work=is_japanese_work(metadata) if japanese_work is None else japanese_work,
        system_instruction=system_instruction,
        **resolve_style_preferences(metadata),
    )
    family = _normalize_prompt_family(prompt_family)
    slot_key = _make_slot_key(model_name, effective_target_language, structured, prompt_family=family)
    slots = metadata.get("context_cache_slots")
    slot = slots.get(slot_key) if isinstance(slots, dict) else None

    if isinstance(slot, dict):
        stored_name = slot.get("name")
        stored_fingerprint = slot.get("fingerprint")
        stored_expiry = slot.get("expiry")
    elif family is None:
        stored_name = metadata.get("context_cache_name")
        stored_fingerprint = metadata.get("context_cache_fingerprint")
        stored_expiry = metadata.get("context_cache_expiry")
    else:
        stored_name = None
        stored_fingerprint = None
        stored_expiry = None

    if not stored_name or stored_fingerprint != current_fingerprint:
        return None
    expiry_dt = _parse_utc_datetime(stored_expiry)
    if expiry_dt is None:
        return None
    effective_ttl = _resolve_cache_ttl_seconds(ttl_seconds)
    margin = timedelta(seconds=_resolve_expiry_margin_seconds(effective_ttl, expiry_margin_seconds))
    if expiry_dt > datetime.now(timezone.utc) + margin:
        if isinstance(slot, dict) and slot.get("resolved_model"):
            register_cache_model(stored_name, slot["resolved_model"])
            record_model_alias_version(model_name, slot["resolved_model"])
        return stored_name
    return None


def _has_valid_in_memory_cache(
    metadata: Dict,
    model_name: str,
    target_language: Optional[str],
    structured: Optional[bool],
    ttl_seconds: int,
    expiry_margin_seconds: Optional[int] = None,
    japanese_work: Optional[bool] = None,
    system_instruction: Optional[str] = None,
    prompt_family: Optional[str] = None,
) -> bool:
    """True when metadata already holds a matching, non-expiring handle outside the TTL renewal window."""
    active_name = get_active_cache_name(
        metadata,
        model_name,
        target_language=target_language,
        structured=structured,
        ttl_seconds=ttl_seconds,
        expiry_margin_seconds=expiry_margin_seconds,
        japanese_work=japanese_work,
        system_instruction=system_instruction,
        prompt_family=prompt_family,
    )
    if active_name is None:
        return False
    effective_target_language = (
        target_language if target_language is not None else metadata.get("target_language", "")
    )
    family = _normalize_prompt_family(prompt_family)
    slot_key = _make_slot_key(model_name, effective_target_language, structured, prompt_family=family)
    slots = metadata.get("context_cache_slots")
    slot = slots.get(slot_key) if isinstance(slots, dict) else None
    stored_expiry = (
        slot.get("expiry")
        if isinstance(slot, dict)
        else (metadata.get("context_cache_expiry") if family is None else None)
    )
    expiry_dt = _parse_utc_datetime(stored_expiry)
    if expiry_dt is None:
        return False
    effective_ttl = _resolve_cache_ttl_seconds(ttl_seconds)
    renewal_window = timedelta(seconds=effective_ttl / 2.0)
    return (expiry_dt - datetime.now(timezone.utc)) >= renewal_window


def _cache_steps(
    metadata: Dict,
    model_name: str,
    target_language: Optional[str],
    structured: Optional[bool],
    max_slots: int,
    japanese_work: Optional[bool] = None,
    ttl_seconds: Optional[int] = None,
    expiry_margin_seconds: Optional[int] = None,
    system_instruction: Optional[str] = None,
    min_tokens: Optional[int] = None,

    prompt_family: Optional[str] = None,
) -> Generator[_CacheRequest, Any, Tuple[Optional[str], Dict]]:
    # 0. Pre-flight model eligibility gate (before any remote op or rate-limiter slot)
    if not is_model_cache_supported(model_name):
        logger.debug(f"Skipping context cache for unsupported model '{model_name}'")
        return None, metadata

    from utils.translation_rules import resolve_style_preferences
    from utils.work_origin import is_japanese_work

    glossary = metadata.get("glossary", {"terms": []})
    context_guide = metadata.get("context_guide", "")
    effective_target_language = (
        target_language if target_language is not None else metadata.get("target_language", "")
    )
    effective_japanese_work = (
        is_japanese_work(metadata) if japanese_work is None else japanese_work
    )
    current_fingerprint = compute_fingerprint(
        glossary,
        context_guide,
        model_name=model_name,
        target_language=effective_target_language,
        structured=structured,
        japanese_work=effective_japanese_work,
        system_instruction=system_instruction,
        **resolve_style_preferences(metadata),
    )

    effective_ttl = _resolve_cache_ttl_seconds(ttl_seconds)
    margin = timedelta(seconds=_resolve_expiry_margin_seconds(effective_ttl, expiry_margin_seconds))
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    family = _normalize_prompt_family(prompt_family)
    slot_key = _make_slot_key(model_name, effective_target_language, structured, prompt_family=family)

    slots = metadata.get("context_cache_slots")
    if not isinstance(slots, dict):
        slots = {}
        metadata["context_cache_slots"] = slots

    # Backward-compatible migration: adopt legacy single-slot metadata if fingerprint matches
    if family is None and slot_key not in slots:
        legacy_name = metadata.get("context_cache_name")
        legacy_fp = metadata.get("context_cache_fingerprint")
        legacy_expiry = metadata.get("context_cache_expiry")
        if legacy_name and legacy_fp == current_fingerprint:
            slots[slot_key] = {
                "name": legacy_name,
                "fingerprint": legacy_fp,
                "expiry": legacy_expiry,
                "last_used": now_iso,
                "failed_fingerprint": None,
                "retry_after": None,
                "non_retryable": False,
                "last_error": None,
            }

    slot = slots.get(slot_key)
    if not isinstance(slot, dict):
        slot = None

    # 1. Check if existing cache in this slot is still valid (outside expiry safety margin)
    stored_name = slot.get("name") if slot else None
    stored_fingerprint = slot.get("fingerprint") if slot else None
    stored_expiry = slot.get("expiry") if slot else None

    if stored_name and stored_fingerprint == current_fingerprint:
        expiry_dt = _parse_utc_datetime(stored_expiry)
        if expiry_dt is not None:
            if expiry_dt > now + margin:
                renewal_window = timedelta(seconds=effective_ttl / 2.0)
                remaining = expiry_dt - now
                if remaining < renewal_window:
                    from utils.rate_limiter import DailyLimitExhausted
                    try:
                        updated_cache = yield ("update", stored_name)
                        if hasattr(updated_cache, "expire_time") and updated_cache.expire_time:
                            new_expiry = (
                                updated_cache.expire_time.isoformat()
                                if hasattr(updated_cache.expire_time, "isoformat")
                                else str(updated_cache.expire_time)
                            )
                        else:
                            new_expiry = (datetime.now(timezone.utc) + timedelta(seconds=effective_ttl)).isoformat()
                        slot["expiry"] = new_expiry
                        stored_expiry = new_expiry
                        _touch_slot(slots, slot_key, slot, now_iso)
                        _sync_legacy_cache_keys(metadata, stored_name, stored_fingerprint, stored_expiry)
                        if slot.get("resolved_model"):
                            register_cache_model(stored_name, slot["resolved_model"])
                            record_model_alias_version(model_name, slot["resolved_model"])
                        logger.debug(
                            f"Renewed valid cache TTL: {stored_name} (slot: {slot_key}, new expiry: {stored_expiry})"
                        )
                        return stored_name, metadata
                    except DailyLimitExhausted:
                        raise
                    except Exception as update_err:
                        if _is_stale_cache_update_error(update_err):
                            logger.debug(
                                f"Cache TTL renewal failed with stale-cache error for '{stored_name}' "
                                f"(slot: {slot_key}): {update_err}; recreating cache"
                            )
                            slot["name"] = None
                            slot["expiry"] = None
                            stored_name = None
                        else:
                            logger.warning(
                                f"Failed to renew TTL for context cache '{stored_name}' "
                                f"(slot: {slot_key}): {update_err}; continuing with existing handle"
                            )
                            _touch_slot(slots, slot_key, slot, now_iso)
                            _sync_legacy_cache_keys(metadata, stored_name, stored_fingerprint, stored_expiry)
                            if slot.get("resolved_model"):
                                register_cache_model(stored_name, slot["resolved_model"])
                                record_model_alias_version(model_name, slot["resolved_model"])
                            return stored_name, metadata
                else:
                    _touch_slot(slots, slot_key, slot, now_iso)
                    _sync_legacy_cache_keys(metadata, stored_name, stored_fingerprint, stored_expiry)
                    if slot.get("resolved_model"):
                        register_cache_model(stored_name, slot["resolved_model"])
                        record_model_alias_version(model_name, slot["resolved_model"])
                    logger.debug(f"Reusing valid cache: {stored_name} (slot: {slot_key})")
                    return stored_name, metadata
        else:
            # No parseable expiry — verify the cache still exists remotely
            from utils.rate_limiter import DailyLimitExhausted
            try:
                yield ("get", stored_name)
                _touch_slot(slots, slot_key, slot, now_iso)
                _sync_legacy_cache_keys(metadata, stored_name, stored_fingerprint, stored_expiry)
                if slot.get("resolved_model"):
                    register_cache_model(stored_name, slot["resolved_model"])
                    record_model_alias_version(model_name, slot["resolved_model"])
                logger.debug(f"Reusing valid cache (no expiry check): {stored_name} (slot: {slot_key})")
                return stored_name, metadata
            except DailyLimitExhausted:
                raise
            except Exception:
                logger.debug(f"Stored cache '{stored_name}' no longer exists")

    # 2. Check negative-cache state BEFORE acquiring a rate-limiter slot
    if slot and slot.get("failed_fingerprint") == current_fingerprint:
        bypass_stale_alias_lockout = False
        if slot.get("non_retryable") and is_unversioned_model_alias(model_name):
            resolved_version = get_cached_model_alias_version(model_name)
            failed_model = _normalize_model_key(slot.get("failed_model"))
            if resolved_version and resolved_version != failed_model:
                bypass_stale_alias_lockout = True
                logger.debug(
                    f"Bypassing stale non-retryable cache lockout for slot '{slot_key}': "
                    f"alias '{model_name}' resolved to '{resolved_version}' "
                    f"(previously failed on '{failed_model or 'unresolved'}')"
                )
        if not bypass_stale_alias_lockout:
            if slot.get("non_retryable"):
                _touch_slot(slots, slot_key, slot, now_iso)
                _sync_legacy_cache_keys(metadata, None, current_fingerprint, None)
                logger.debug(f"Skipping cache creation for slot '{slot_key}': non-retryable failure cached")
                return None, metadata
            retry_after_dt = _parse_utc_datetime(slot.get("retry_after"))
            if retry_after_dt is not None and retry_after_dt > now:
                _touch_slot(slots, slot_key, slot, now_iso)
                _sync_legacy_cache_keys(metadata, None, current_fingerprint, None)
                logger.debug(
                    f"Skipping cache creation for slot '{slot_key}': cooldown active until {slot.get('retry_after')}"
                )
                return None, metadata

    # 2b. Pre-flight token-size gate before creating a cache
    if system_instruction is not None:
        from utils.token_helper import estimate_tokens

        token_floor = get_min_cache_tokens(model_name) if min_tokens is None else max(0, int(min_tokens))
        estimated = estimate_tokens(system_instruction)
        if estimated < token_floor:
            if min_tokens is not None:
                logger.debug(
                    f"Skipping context cache for slot '{slot_key}': estimated {estimated} tokens < floor {token_floor}"
                )
                return None, metadata
            borderline_floor = int(token_floor * _BORDERLINE_FLOOR_RATIO)
            if estimated < borderline_floor:
                logger.debug(
                    f"Skipping context cache for slot '{slot_key}': estimated {estimated} tokens < floor {token_floor}"
                )
                return None, metadata
            # Borderline instruction (e.g. Spanish/French base or English + modest glossary):
            # verify with accurate token count (cached) or calibrated fallback before skipping.
            from utils.rate_limiter import DailyLimitExhausted

            count_model = get_cached_model_alias_version(model_name) or model_name
            instr_hash = hashlib.sha256(system_instruction.encode("utf-8")).hexdigest()
            count_cache_key = (_normalize_model_key(count_model), instr_hash)
            with _token_count_lock:
                exact_tokens = _token_count_cache.get(count_cache_key)
            if exact_tokens is None:
                try:
                    counted = yield ("count_tokens", count_model)
                    if isinstance(counted, int) and not isinstance(counted, bool) and counted > 0:
                        exact_tokens = counted
                        with _token_count_lock:
                            if len(_token_count_cache) >= _MAX_TOKEN_COUNT_CACHE:
                                _token_count_cache.pop(next(iter(_token_count_cache)), None)
                            _token_count_cache[count_cache_key] = exact_tokens
                except DailyLimitExhausted:
                    raise
                except Exception as count_err:
                    logger.debug(
                        f"Borderline token count failed for slot '{slot_key}' ({count_err}); "
                        f"using calibrated estimate"
                    )
            if exact_tokens is not None:
                api_min_tokens = _get_api_min_cache_tokens(model_name)
                if exact_tokens < api_min_tokens:
                    logger.debug(
                        f"Skipping context cache for slot '{slot_key}': exact {exact_tokens} tokens < {api_min_tokens}"
                    )
                    return None, metadata
            else:
                calibrated = _estimate_calibrated_tokens(system_instruction)
                if calibrated < token_floor:
                    logger.debug(
                        f"Skipping context cache for slot '{slot_key}': "
                        f"calibrated {calibrated} tokens < floor {token_floor}"
                    )
                    return None, metadata

    # 3. Fingerprint mismatch or cache expired/missing — delete ONLY this slot's remote cache
    if stored_name:
        yield ("delete", stored_name)
        if slot is not None:
            slot["name"] = None
            slot["expiry"] = None

    # 4. Create new cache with rate limiter pacing (resolving unversioned -latest aliases)
    from utils.rate_limiter import DailyLimitExhausted
    try:
        cache = yield ("create", None)
        if cache is None:
            return None, metadata

        resolved_model = get_cached_model_alias_version(model_name) or model_name
        # Prefer concrete model returned by caches.create if available
        cache_model_raw = getattr(cache, "model", None)
        if isinstance(cache_model_raw, str):
            cache_model_key = _normalize_model_key(cache_model_raw)
            if cache_model_key and not cache_model_key.endswith("-latest"):
                resolved_model = cache_model_key
                if is_unversioned_model_alias(model_name):
                    record_model_alias_version(model_name, resolved_model)

        # Parse expiry from cache response
        cache_expiry = None
        if hasattr(cache, "expire_time") and cache.expire_time:
            cache_expiry = cache.expire_time.isoformat()

        slots.pop(slot_key, None)
        slots[slot_key] = {
            "name": cache.name,
            "fingerprint": current_fingerprint,
            "expiry": cache_expiry,
            "resolved_model": resolved_model,
            "last_used": datetime.now(timezone.utc).isoformat(),
            "failed_fingerprint": None,
            "failed_model": None,
            "retry_after": None,
            "non_retryable": False,
            "last_error": None,
        }
        register_cache_model(cache.name, resolved_model)
        for evicted_name in _evict_lru_slots(slots, slot_key, max_slots):
            yield ("delete", evicted_name)
        _sync_legacy_cache_keys(metadata, cache.name, current_fingerprint, cache_expiry)
        logger.debug(
            f"Created new cache: {cache.name} (slot: {slot_key}, model: {resolved_model}, "
            f"fingerprint: {current_fingerprint})"
        )
        return cache.name, metadata

    except DailyLimitExhausted:
        raise

    except Exception as e:
        token_too_small = _is_token_too_small_cache_error(e)
        model_unsupported = (not token_too_small) and _is_model_unsupported_cache_error(e)
        resolved_failed_model = get_cached_model_alias_version(model_name) or model_name
        failed_model_key = _normalize_model_key(resolved_failed_model) or resolved_failed_model
        if model_unsupported:
            mark_model_cache_unsupported(resolved_failed_model)
        non_retryable = token_too_small or model_unsupported or _is_non_retryable_cache_error(e)
        if model_unsupported or non_retryable:
            _log_cache_disablement_warning(
                resolved_failed_model,
                slot_key,
                current_fingerprint,
                e,
                model_unsupported=model_unsupported,
            )
        else:
            logger.debug(f"Failed to create cache for slot '{slot_key}' (will proceed without): {e}")
        cooldown_secs = (
            NON_RETRYABLE_COOLDOWN_SECONDS if non_retryable else TRANSIENT_FAILURE_COOLDOWN_SECONDS
        )
        fail_now = datetime.now(timezone.utc)
        retry_after_iso = (fail_now + timedelta(seconds=cooldown_secs)).isoformat()

        slots.pop(slot_key, None)
        slots[slot_key] = {
            "name": None,
            "fingerprint": current_fingerprint,
            "expiry": None,
            "last_used": fail_now.isoformat(),
            "failed_fingerprint": current_fingerprint,
            "failed_model": failed_model_key,
            "retry_after": retry_after_iso,
            "non_retryable": non_retryable,
            "last_error": str(e)[:300],
        }
        for evicted_name in _evict_lru_slots(slots, slot_key, max_slots):
            yield ("delete", evicted_name)
        _sync_legacy_cache_keys(metadata, None, current_fingerprint, None)
        return None, metadata


def _create_remote_cache(
    metadata: Dict,
    model_name: str,
    system_instruction: str,
    ttl_seconds: Optional[int] = None,
) -> Any:
    effective_ttl = _resolve_cache_ttl_seconds(ttl_seconds)
    effective_model = model_name
    if is_unversioned_model_alias(model_name):
        cached_version = get_cached_model_alias_version(model_name)
        if cached_version:
            effective_model = cached_version
        else:
            resolved = None
            try:
                resolved = _resolve_model_alias_remote(model_name)
            except Exception as resolve_err:
                if _is_rate_limit_error(resolve_err):
                    raise
                logger.debug(f"Could not resolve model alias '{model_name}': {resolve_err}")
            if not resolved:
                logger.debug(
                    f"Deferring context cache creation for unresolved model alias '{model_name}' "
                    f"until a concrete model_version is observed"
                )
                return None
            effective_model = resolved
        if not is_model_cache_supported(effective_model):
            logger.debug(
                f"Skipping context cache for alias '{model_name}': "
                f"resolved model '{effective_model}' is unsupported"
            )
            return None
    client = _get_client()
    return client.caches.create(
        model=effective_model,
        config=genai_types.CreateCachedContentConfig(
            display_name=f"omnisub_{metadata.get('show_name', 'project')}",
            system_instruction=system_instruction,
            ttl=f"{effective_ttl}s",
        ),
    )


def _update_remote_cache(
    cache_name: str,
    ttl_seconds: Optional[int] = None,
) -> Any:
    effective_ttl = _resolve_cache_ttl_seconds(ttl_seconds)
    client = _get_client()
    return client.caches.update(
        name=cache_name,
        config=genai_types.UpdateCachedContentConfig(
            ttl=f"{effective_ttl}s",
        ),
    )


def _get_remote_cache(name: str) -> Any:
    return _get_client().caches.get(name=name)


def get_or_create_cache(
    metadata: Dict,
    model_name: str,
    system_instruction: str,
    target_language: Optional[str] = None,
    structured: Optional[bool] = None,
    max_slots: int = DEFAULT_MAX_CACHE_SLOTS,
    japanese_work: Optional[bool] = None,
    ttl_seconds: Optional[int] = None,
    expiry_margin_seconds: Optional[int] = None,
    min_tokens: Optional[int] = None,

    prompt_family: Optional[str] = None,
) -> Tuple[Optional[str], Dict]:
    """
    Get an existing cache or create a new one for translation.

    Maintains a per-project multi-slot registry (`context_cache_slots`) keyed by
    `(model_name, target_language, structured[, prompt_family])` with LRU eviction and per-slot
    negative-cache cooldowns on creation failure. Legacy single-slot keys
    (`context_cache_name`, `context_cache_fingerprint`, `context_cache_expiry`)
    are kept synchronized with the active slot for backward compatibility.

    Blocking (Gemini SDK calls, ``acquire_sync``): from async code use ``get_or_create_cache_async``.

    Args:
        metadata: Project metadata dict (modified in-place with cache info)
        model_name: Gemini model name (caches are model-specific)
        system_instruction: Full system instruction for the translator agent
        target_language: Optional active target language (defaults to metadata["target_language"])
        structured: Optional structured output mode flag for fingerprinting
        max_slots: Maximum number of cache slots to retain per project (LRU eviction)
        japanese_work: Optional Japanese work origin flag for fingerprinting
        ttl_seconds: Optional explicit TTL in seconds (defaults to global context_cache_ttl_seconds)
        expiry_margin_seconds: Optional safety margin before expiry (defaults to 300s, max TTL // 2)
        min_tokens: Optional minimum estimated token floor (defaults to model-aware floor; 0 disables)
        prompt_family: Optional namespace suffix for incompatible prompt families (e.g. "rescue")

    Returns:
        Tuple of (cache_name or None, updated metadata)
    """
    effective_ttl = _resolve_cache_ttl_seconds(ttl_seconds)
    steps = _cache_steps(
        metadata,
        model_name,
        target_language,
        structured,
        max_slots,
        japanese_work=japanese_work,
        ttl_seconds=effective_ttl,
        expiry_margin_seconds=expiry_margin_seconds,
        system_instruction=system_instruction,
        min_tokens=min_tokens,
        prompt_family=prompt_family,
    )
    reply: Any = None
    error: Optional[BaseException] = None
    while True:
        try:
            op, arg = steps.throw(error) if error is not None else steps.send(reply)
        except StopIteration as done:
            return done.value
        reply, error = None, None
        try:
            from utils.api_call_wrapper import rate_limited_call_sync
            from utils.rate_limiter import DailyLimitExhausted, per_model_rate_limiter

            limiter = per_model_rate_limiter.get_limiter(model_name)
            if op == "get":
                reply = rate_limited_call_sync(lambda arg=arg: _get_remote_cache(arg), limiter)
            elif op == "update":
                reply = rate_limited_call_sync(
                    lambda arg=arg: _update_remote_cache(arg, ttl_seconds=effective_ttl),
                    limiter,
                )
            elif op == "count_tokens":
                count_model = arg or model_name
                reply = rate_limited_call_sync(
                    lambda m=count_model: _count_remote_tokens(m, system_instruction),
                    limiter,
                )
            elif op == "delete":
                if _defer_if_pinned(arg):
                    logger.debug(f"Deferring delete of pinned cache: {arg}")
                    continue
                try:
                    rate_limited_call_sync(lambda arg=arg: _delete_remote_cache(arg), limiter)
                except DailyLimitExhausted:
                    raise
                except Exception as del_err:
                    logger.debug(f"Could not delete cache '{arg}': {del_err}")
            elif op == "create":
                reply = rate_limited_call_sync(
                    lambda: _create_remote_cache(
                        metadata, model_name, system_instruction, ttl_seconds=effective_ttl
                    ),
                    limiter,
                )
        except Exception as e:
            error = e


# Backward-compatibility alias
get_or_create_context_cache = get_or_create_cache

# Reference to the unpatched synchronous implementation so get_or_create_cache_async
# can honor monkeypatches applied to utils.cache_manager.get_or_create_cache in tests.
_DEFAULT_GET_OR_CREATE_CACHE = get_or_create_cache


async def get_or_create_cache_async(
    metadata: Dict,
    model_name: str,
    system_instruction: str,
    target_language: Optional[str] = None,
    structured: Optional[bool] = None,
    max_slots: int = DEFAULT_MAX_CACHE_SLOTS,
    japanese_work: Optional[bool] = None,
    ttl_seconds: Optional[int] = None,
    expiry_margin_seconds: Optional[int] = None,
    project_name: Optional[str] = None,
    min_tokens: Optional[int] = None,

    prompt_family: Optional[str] = None,
) -> Tuple[Optional[str], Dict]:
    """
    Async version of get_or_create_cache for asyncio callers: the same slots, cooldowns and eviction.

    A valid cache in the slot is returned without leaving the event loop. Otherwise a per-project-and-slot
    asyncio.Lock serializes creation, reloads persisted cache metadata after acquiring the lock so waiting
    coroutines reuse a handle created by the first caller, awaits the rate limiter (``acquire()``), and runs
    Gemini SDK calls (get, delete, create) in worker threads.
    """
    if get_or_create_cache is not _DEFAULT_GET_OR_CREATE_CACHE:
        forward_kwargs = dict(target_language=target_language, structured=structured)
        if japanese_work is not None:
            forward_kwargs["japanese_work"] = japanese_work
        if min_tokens is not None:
            forward_kwargs["min_tokens"] = min_tokens
        if prompt_family is not None:
            forward_kwargs["prompt_family"] = prompt_family
        result = get_or_create_cache(
            metadata,
            model_name,
            system_instruction,
            **forward_kwargs,
        )
        if inspect.isawaitable(result):
            return await result
        return result

    if not is_model_cache_supported(model_name):
        logger.debug(f"Skipping context cache for unsupported model '{model_name}'")
        return None, metadata

    effective_ttl = _resolve_cache_ttl_seconds(ttl_seconds)
    effective_target_language = (
        target_language
        if target_language is not None
        else (metadata.get("target_language", "") if isinstance(metadata, dict) else "")
    )
    slot_key = _make_slot_key(
        model_name,
        effective_target_language,
        structured,
        prompt_family=prompt_family,
    )
    effective_project = (
        project_name
        or (metadata.get("project_name") if isinstance(metadata, dict) else None)
        or (metadata.get("show_name") if isinstance(metadata, dict) else None)
        or ""
    )

    slot_lock = _get_slot_lock(effective_project, slot_key)
    async with slot_lock:
        # Fast path: avoid worker-thread hop when metadata already holds a valid handle
        # or when the instruction is unconditionally below the hard token floor.
        below_hard_floor = False
        if system_instruction is not None:
            from utils.token_helper import estimate_tokens
            _token_floor = get_min_cache_tokens(model_name) if min_tokens is None else max(0, int(min_tokens))
            _estimated = estimate_tokens(system_instruction)
            below_hard_floor = _estimated < (
                _token_floor if min_tokens is not None else int(_token_floor * _BORDERLINE_FLOOR_RATIO)
            )
        if effective_project and not below_hard_floor and not _has_valid_in_memory_cache(
            metadata,
            model_name,
            target_language,
            structured,
            ttl_seconds=effective_ttl,
            expiry_margin_seconds=expiry_margin_seconds,
            japanese_work=japanese_work,
            system_instruction=system_instruction,
            prompt_family=prompt_family,
        ):
            try:
                from utils import storage
                disk_meta = await asyncio.to_thread(storage.load_project_metadata, effective_project)
                if isinstance(disk_meta, dict) and isinstance(metadata, dict):
                    for key in _CACHE_METADATA_KEYS:
                        if key in disk_meta:
                            metadata[key] = copy.deepcopy(disk_meta[key])
            except Exception as reload_err:
                logger.debug(f"Could not reload cache metadata for '{effective_project}': {reload_err}")

        steps = _cache_steps(
            metadata,
            model_name,
            target_language,
            structured,
            max_slots,
            japanese_work=japanese_work,
            ttl_seconds=effective_ttl,
            expiry_margin_seconds=expiry_margin_seconds,
            system_instruction=system_instruction,
            min_tokens=min_tokens,
            prompt_family=prompt_family,
        )
        reply: Any = None
        error: Optional[BaseException] = None
        mutated_remote = False
        while True:
            try:
                op, arg = steps.throw(error) if error is not None else steps.send(reply)
            except StopIteration as done:
                cache_name, updated_meta = done.value
                if mutated_remote and effective_project and isinstance(updated_meta, dict):
                    try:
                        await persist_cache_metadata_async(
                            effective_project,
                            updated_meta,
                            slot_key=slot_key,
                            max_slots=max_slots,
                        )
                    except Exception as persist_err:
                        logger.debug(
                            f"Could not persist cache metadata for '{effective_project}': {persist_err}"
                        )
                return cache_name, updated_meta
            reply, error = None, None
            try:
                from utils.api_call_wrapper import rate_limited_call
                from utils.rate_limiter import DailyLimitExhausted, per_model_rate_limiter

                limiter = per_model_rate_limiter.get_limiter(model_name)
                if op == "get":
                    reply = await rate_limited_call(
                        lambda arg=arg: asyncio.to_thread(_get_remote_cache, arg),
                        limiter,
                    )
                elif op == "update":
                    reply = await rate_limited_call(
                        lambda arg=arg: asyncio.to_thread(_update_remote_cache, arg, effective_ttl),
                        limiter,
                    )
                    mutated_remote = True
                elif op == "count_tokens":
                    count_model = arg or model_name
                    reply = await rate_limited_call(
                        lambda m=count_model: asyncio.to_thread(_count_remote_tokens, m, system_instruction),
                        limiter,
                    )
                elif op == "delete":
                    if _defer_if_pinned(arg):
                        logger.debug(f"Deferring delete of pinned cache: {arg}")
                        continue
                    mutated_remote = True
                    try:
                        await rate_limited_call(
                            lambda arg=arg: asyncio.to_thread(_delete_remote_cache, arg),
                            limiter,
                        )
                    except DailyLimitExhausted:
                        raise
                    except Exception as del_err:
                        logger.debug(f"Could not delete cache '{arg}': {del_err}")
                elif op == "create":
                    try:
                        reply = await rate_limited_call(
                            lambda: asyncio.to_thread(
                                _create_remote_cache, metadata, model_name, system_instruction, effective_ttl
                            ),
                            limiter,
                        )
                        if reply is not None:
                            mutated_remote = True
                    except Exception:
                        mutated_remote = True
                        raise
            except Exception as e:
                error = e
