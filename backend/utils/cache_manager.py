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

import copy
import hashlib
import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple

from google import genai
from google.genai import types as genai_types

logger = logging.getLogger(__name__)

_CACHE_METADATA_KEYS = (
    "context_cache_name",
    "context_cache_fingerprint",
    "context_cache_expiry",
    "context_cache_slots",
)

DEFAULT_MAX_CACHE_SLOTS = 8
TRANSIENT_FAILURE_COOLDOWN_SECONDS = 300
NON_RETRYABLE_COOLDOWN_SECONDS = 86400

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

_client_lock = threading.Lock()
_client_cache: Dict[Tuple[str, Any], Any] = {}


def _make_slot_key(
    model_name: str,
    target_language: str,
    structured: Optional[bool],
) -> str:
    """Return a deterministic JSON-safe slot key for (model_name, target_language, structured)."""
    structured_tag = "none" if structured is None else ("true" if structured else "false")
    return f"{model_name or ''}::{target_language or ''}::{structured_tag}"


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


def _delete_remote_cache(cache_name: str) -> None:
    """Best-effort delete of a single remote Gemini cached content handle."""
    if not cache_name:
        return
    try:
        client = _get_client()
        client.caches.delete(name=cache_name)
        logger.debug(f"Deleted old cache: {cache_name}")
    except Exception as e:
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
) -> None:
    """Bound context_cache_slots to max_slots via LRU eviction and delete evicted remote caches."""
    cap = max(1, int(max_slots))
    if len(slots) <= cap:
        return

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
    for _, _, evict_key in candidates[:to_evict]:
        evicted = slots.pop(evict_key, None)
        if isinstance(evicted, dict) and evicted.get("name"):
            _delete_remote_cache(evicted["name"])


def _get_client(api_key: Optional[str] = None) -> genai.Client:
    """Return a cached thread-safe genai.Client keyed by sha256 of api_key."""
    effective_key = api_key or os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY") or ""
    key_hash = hashlib.sha256(effective_key.encode("utf-8")).hexdigest()
    # Key by (sha256(api_key), genai.Client) so monkeypatched test clients never collide.
    cache_key = (key_hash, genai.Client)
    with _client_lock:
        client = _client_cache.get(cache_key)
        if client is None:
            client = genai.Client(api_key=effective_key) if effective_key else genai.Client()
            _client_cache[cache_key] = client
        return client


def clear_client_cache() -> None:
    """Clear the cached genai.Client instances (for tests)."""
    with _client_lock:
        _client_cache.clear()


def glossary_term_sort_key(term: Dict[str, Any]) -> Tuple[str, str, str]:
    """Deterministic sort key for glossary entries matching rendered table order."""
    return (
        str(term.get("term") or ""),
        str(term.get("sense") or "").strip(),
        str(term.get("translation") or ""),
    )


def compute_fingerprint(
    glossary: Dict,
    context_guide: str,
    model_name: str = "",
    target_language: str = "",
    structured: Optional[bool] = None,
) -> str:
    """
    Compute a deterministic hash of glossary + context guide (+ optional model/language/structured).
    
    Used to detect when cached content is stale and needs recreation.
    Changes to glossary terms, context guide text, model, target language, or
    structured mode will produce a different fingerprint.
    """
    # Sort terms by (term, sense, translation) for deterministic ordering matching rendered rows
    terms = sorted(
        glossary.get("terms") or [],
        key=glossary_term_sort_key,
    )
    data = {"terms": terms, "context_guide": context_guide}
    if model_name:
        data["model_name"] = model_name
    if target_language:
        data["target_language"] = target_language
    if structured is not None:
        data["structured"] = bool(structured)
    payload = json.dumps(data, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def invalidate_cache(metadata: Dict) -> Dict:
    """
    Clear all cached content references from project metadata.
    
    Call this whenever glossary or context_guide is modified.
    Deletes every remote cache tracked in context_cache_slots as well as any
    legacy context_cache_name, then clears all cache metadata fields.
    Returns the updated metadata dict (caller must save it).
    """
    cache_names = []
    seen = set()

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

    for cache_name in cache_names:
        _delete_remote_cache(cache_name)

    _sync_legacy_cache_keys(metadata, None, None, None)
    metadata["context_cache_slots"] = {}
    return metadata


def invalidate_project_cache(project_name: str) -> Optional[Dict]:
    """
    Delete all remote caches, clear context_cache_* fields, and persist project.json
    atomically under storage.get_project_lock(project_name).
    """
    from utils import storage

    with storage.get_project_lock(project_name):
        metadata = storage.load_project_metadata(project_name)
        if not metadata:
            return None
        invalidate_cache(metadata)
        storage.save_project_metadata(project_name, metadata)
        return metadata


def persist_cache_metadata(project_name: str, cache_metadata: Dict) -> Optional[Dict]:
    """
    Atomically merge only context_cache_* keys into fresh disk metadata under the
    project lock so concurrent glossary/context edits are never overwritten.
    """
    if not project_name or not isinstance(cache_metadata, dict):
        return None

    from utils import storage

    with storage.get_project_lock(project_name):
        fresh = storage.load_project_metadata(project_name)
        if not fresh:
            return None
        merged = dict(fresh)
        changed = False
        for key in _CACHE_METADATA_KEYS:
            if key in cache_metadata:
                incoming_val = copy.deepcopy(cache_metadata[key])
                if merged.get(key) != incoming_val:
                    merged[key] = incoming_val
                    changed = True
        if changed:
            storage.save_project_metadata(project_name, merged)
        return merged


def get_or_create_cache(
    metadata: Dict,
    model_name: str,
    system_instruction: str,
    target_language: Optional[str] = None,
    structured: Optional[bool] = None,
    max_slots: int = DEFAULT_MAX_CACHE_SLOTS,
) -> Tuple[Optional[str], Dict]:
    """
    Get an existing cache or create a new one for translation.

    Maintains a per-project multi-slot registry (`context_cache_slots`) keyed by
    `(model_name, target_language, structured)` with LRU eviction and per-slot
    negative-cache cooldowns on creation failure. Legacy single-slot keys
    (`context_cache_name`, `context_cache_fingerprint`, `context_cache_expiry`)
    are kept synchronized with the active slot for backward compatibility.

    Args:
        metadata: Project metadata dict (modified in-place with cache info)
        model_name: Gemini model name (caches are model-specific)
        system_instruction: Full system instruction for the translator agent
        target_language: Optional active target language (defaults to metadata["target_language"])
        structured: Optional structured output mode flag for fingerprinting
        max_slots: Maximum number of cache slots to retain per project (LRU eviction)

    Returns:
        Tuple of (cache_name or None, updated metadata)
    """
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
    )

    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    slot_key = _make_slot_key(model_name, effective_target_language, structured)

    slots = metadata.get("context_cache_slots")
    if not isinstance(slots, dict):
        slots = {}
        metadata["context_cache_slots"] = slots

    # Backward-compatible migration: adopt legacy single-slot metadata if fingerprint matches
    if slot_key not in slots:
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

    # 1. Check if existing cache in this slot is still valid
    stored_name = slot.get("name") if slot else None
    stored_fingerprint = slot.get("fingerprint") if slot else None
    stored_expiry = slot.get("expiry") if slot else None

    if stored_name and stored_fingerprint == current_fingerprint:
        expiry_dt = _parse_utc_datetime(stored_expiry)
        if expiry_dt is not None:
            if expiry_dt > now:
                slot["last_used"] = now_iso
                slots.pop(slot_key, None)
                slots[slot_key] = slot
                _sync_legacy_cache_keys(metadata, stored_name, stored_fingerprint, stored_expiry)
                logger.debug(f"Reusing valid cache: {stored_name} (slot: {slot_key})")
                return stored_name, metadata
        else:
            # No parseable expiry — verify the cache still exists remotely
            try:
                client = _get_client()
                client.caches.get(name=stored_name)
                slot["last_used"] = now_iso
                slots.pop(slot_key, None)
                slots[slot_key] = slot
                _sync_legacy_cache_keys(metadata, stored_name, stored_fingerprint, stored_expiry)
                logger.debug(f"Reusing valid cache (no expiry check): {stored_name} (slot: {slot_key})")
                return stored_name, metadata
            except Exception:
                logger.debug(f"Stored cache '{stored_name}' no longer exists")

    # 2. Check negative-cache state BEFORE acquiring a rate-limiter slot
    if slot and slot.get("failed_fingerprint") == current_fingerprint:
        if slot.get("non_retryable"):
            slot["last_used"] = now_iso
            slots.pop(slot_key, None)
            slots[slot_key] = slot
            _sync_legacy_cache_keys(metadata, None, current_fingerprint, None)
            logger.debug(f"Skipping cache creation for slot '{slot_key}': non-retryable failure cached")
            return None, metadata
        retry_after_dt = _parse_utc_datetime(slot.get("retry_after"))
        if retry_after_dt is not None and retry_after_dt > now:
            slot["last_used"] = now_iso
            slots.pop(slot_key, None)
            slots[slot_key] = slot
            _sync_legacy_cache_keys(metadata, None, current_fingerprint, None)
            logger.debug(
                f"Skipping cache creation for slot '{slot_key}': cooldown active until {slot.get('retry_after')}"
            )
            return None, metadata

    # 3. Fingerprint mismatch or cache expired/missing — delete ONLY this slot's remote cache
    if stored_name:
        _delete_remote_cache(stored_name)
        if slot is not None:
            slot["name"] = None
            slot["expiry"] = None

    # 4. Create new cache with rate limiter pacing
    try:
        from utils.rate_limiter import per_model_rate_limiter

        limiter = per_model_rate_limiter.get_limiter(model_name)
        limiter.acquire_sync()
        client = _get_client()

        cache = client.caches.create(
            model=model_name,
            config=genai_types.CreateCachedContentConfig(
                display_name=f"omnisub_{metadata.get('show_name', 'project')}",
                system_instruction=system_instruction,
                ttl="3600s",  # 1 hour
            ),
        )

        # Parse expiry from cache response
        cache_expiry = None
        if hasattr(cache, "expire_time") and cache.expire_time:
            cache_expiry = cache.expire_time.isoformat()

        slots.pop(slot_key, None)
        slots[slot_key] = {
            "name": cache.name,
            "fingerprint": current_fingerprint,
            "expiry": cache_expiry,
            "last_used": datetime.now(timezone.utc).isoformat(),
            "failed_fingerprint": None,
            "retry_after": None,
            "non_retryable": False,
            "last_error": None,
        }
        _evict_lru_slots(slots, slot_key, max_slots)
        _sync_legacy_cache_keys(metadata, cache.name, current_fingerprint, cache_expiry)
        logger.debug(f"Created new cache: {cache.name} (slot: {slot_key}, fingerprint: {current_fingerprint})")
        return cache.name, metadata

    except Exception as e:
        logger.debug(f"Failed to create cache for slot '{slot_key}' (will proceed without): {e}")
        non_retryable = _is_non_retryable_cache_error(e)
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
            "retry_after": retry_after_iso,
            "non_retryable": non_retryable,
            "last_error": str(e)[:300],
        }
        _evict_lru_slots(slots, slot_key, max_slots)
        _sync_legacy_cache_keys(metadata, None, current_fingerprint, None)
        return None, metadata


# Backward-compatibility alias
get_or_create_context_cache = get_or_create_cache

