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
import hashlib
import inspect
import json
import logging
import os
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from google import genai
from google.genai import types as genai_types

logger = logging.getLogger(__name__)

_CACHE_METADATA_KEYS = (
    "context_cache_name",
    "context_cache_fingerprint",
    "context_cache_expiry",
)

_client_lock = threading.Lock()
_client_cache: Dict[Tuple[str, Any], Any] = {}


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
    Clear cached content references from project metadata.
    
    Call this whenever glossary or context_guide is modified.
    Returns the updated metadata dict (caller must save it).
    """
    old_cache_name = metadata.get("context_cache_name")

    # Try to delete the remote cache if it exists
    if old_cache_name:
        try:
            client = _get_client()
            client.caches.delete(name=old_cache_name)
            logger.debug(f"Deleted old cache: {old_cache_name}")
        except Exception as e:
            # Cache may have already expired or been deleted — that's fine
            logger.debug(f"Could not delete cache '{old_cache_name}': {e}")

    metadata["context_cache_name"] = None
    metadata["context_cache_expiry"] = None
    metadata["context_cache_fingerprint"] = None
    return metadata


def invalidate_project_cache(project_name: str) -> Optional[Dict]:
    """
    Delete the remote cache, clear context_cache_* fields, and persist project.json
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
            if key in cache_metadata and merged.get(key) != cache_metadata[key]:
                merged[key] = cache_metadata[key]
                changed = True
        if changed:
            storage.save_project_metadata(project_name, merged)
        return merged


async def persist_cache_metadata_async(project_name: str, cache_metadata: Dict) -> Optional[Dict]:
    """
    Async wrapper around persist_cache_metadata that offloads the project lock
    and disk I/O to a worker thread so the asyncio event loop is never blocked.
    """
    cache_snapshot = dict(cache_metadata) if isinstance(cache_metadata, dict) else cache_metadata
    return await asyncio.to_thread(persist_cache_metadata, project_name, cache_snapshot)


async def _invalidate_cache_async(metadata: Dict) -> Dict:
    """
    Async counterpart of invalidate_cache that offloads remote cache deletion
    to a worker thread while clearing metadata keys on the event loop.
    """
    old_cache_name = metadata.get("context_cache_name")

    if old_cache_name:
        try:
            def _delete_old_cache() -> None:
                client = _get_client()
                client.caches.delete(name=old_cache_name)

            await asyncio.to_thread(_delete_old_cache)
            logger.debug(f"Deleted old cache: {old_cache_name}")
        except Exception as e:
            # Cache may have already expired or been deleted — that's fine
            logger.debug(f"Could not delete cache '{old_cache_name}': {e}")

    metadata["context_cache_name"] = None
    metadata["context_cache_expiry"] = None
    metadata["context_cache_fingerprint"] = None
    return metadata


def get_or_create_cache(
    metadata: Dict,
    model_name: str,
    system_instruction: str,
    target_language: Optional[str] = None,
    structured: Optional[bool] = None,
) -> Tuple[Optional[str], Dict]:
    """
    Get an existing cache or create a new one for translation.
    
    Uses fingerprint comparison to detect stale caches. If the glossary
    or context guide has changed since the cache was created, the old
    cache is invalidated and a new one is created.
    
    Args:
        metadata: Project metadata dict (modified in-place with cache info)
        model_name: Gemini model name (caches are model-specific)
        system_instruction: Full system instruction for the translator agent
        target_language: Optional active target language (defaults to metadata["target_language"])
        structured: Optional structured output mode flag for fingerprinting
        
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

    # Check if existing cache is still valid
    stored_name = metadata.get("context_cache_name")
    stored_fingerprint = metadata.get("context_cache_fingerprint")
    stored_expiry = metadata.get("context_cache_expiry")

    if stored_name and stored_fingerprint == current_fingerprint:
        # Check if cache hasn't expired
        if stored_expiry:
            try:
                expiry_dt = datetime.fromisoformat(stored_expiry)
                if expiry_dt > datetime.now(timezone.utc):
                    logger.debug(f"Reusing valid cache: {stored_name}")
                    return stored_name, metadata
            except (ValueError, TypeError):
                pass
        # If we can't parse the expiry, verify the cache still exists
        try:
            client = _get_client()
            client.caches.get(name=stored_name)
            logger.debug(f"Reusing valid cache (no expiry check): {stored_name}")
            return stored_name, metadata
        except Exception:
            logger.debug(f"Stored cache '{stored_name}' no longer exists")

    # Fingerprint mismatch or cache expired/missing — invalidate and recreate
    if stored_name:
        invalidate_cache(metadata)

    # Create new cache with rate limiter pacing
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

        metadata["context_cache_name"] = cache.name
        metadata["context_cache_fingerprint"] = current_fingerprint
        metadata["context_cache_expiry"] = cache_expiry
        logger.debug(f"Created new cache: {cache.name} (fingerprint: {current_fingerprint})")
        return cache.name, metadata

    except Exception as e:
        logger.debug(f"Failed to create cache (will proceed without): {e}")
        metadata["context_cache_name"] = None
        metadata["context_cache_fingerprint"] = current_fingerprint
        metadata["context_cache_expiry"] = None
        return None, metadata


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
) -> Tuple[Optional[str], Dict]:
    """
    Async version of get_or_create_cache for asyncio callers.

    Checks fingerprint and expiry in memory (returning immediately on valid
    hits without a thread-pool hop), awaits RateLimiter.acquire() instead of
    blocking in acquire_sync(), and offloads synchronous Gemini SDK calls
    (get, delete, create) to worker threads via asyncio.to_thread.
    """
    if get_or_create_cache is not _DEFAULT_GET_OR_CREATE_CACHE:
        result = get_or_create_cache(
            metadata,
            model_name,
            system_instruction,
            target_language=target_language,
            structured=structured,
        )
        if inspect.isawaitable(result):
            return await result
        return result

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

    # Check if existing cache is still valid
    stored_name = metadata.get("context_cache_name")
    stored_fingerprint = metadata.get("context_cache_fingerprint")
    stored_expiry = metadata.get("context_cache_expiry")

    if stored_name and stored_fingerprint == current_fingerprint:
        # Check if cache hasn't expired (pure in-memory fast path, no thread-pool hop)
        if stored_expiry:
            try:
                expiry_dt = datetime.fromisoformat(stored_expiry)
                if expiry_dt > datetime.now(timezone.utc):
                    logger.debug(f"Reusing valid cache: {stored_name}")
                    return stored_name, metadata
            except (ValueError, TypeError):
                pass
        # If we can't parse the expiry, verify the cache still exists off the event loop
        try:
            def _get_existing_cache() -> Any:
                client = _get_client()
                return client.caches.get(name=stored_name)

            await asyncio.to_thread(_get_existing_cache)
            logger.debug(f"Reusing valid cache (no expiry check): {stored_name}")
            return stored_name, metadata
        except Exception:
            logger.debug(f"Stored cache '{stored_name}' no longer exists")

    # Fingerprint mismatch or cache expired/missing — invalidate and recreate
    if stored_name:
        await _invalidate_cache_async(metadata)

    # Create new cache with non-blocking rate limiter pacing
    try:
        from utils.rate_limiter import per_model_rate_limiter

        limiter = per_model_rate_limiter.get_limiter(model_name)
        acquire_result = limiter.acquire()
        if inspect.isawaitable(acquire_result):
            await acquire_result

        display_name = f"omnisub_{metadata.get('show_name', 'project')}"

        def _create_remote_cache() -> Any:
            client = _get_client()
            return client.caches.create(
                model=model_name,
                config=genai_types.CreateCachedContentConfig(
                    display_name=display_name,
                    system_instruction=system_instruction,
                    ttl="3600s",  # 1 hour
                ),
            )

        cache = await asyncio.to_thread(_create_remote_cache)

        # Parse expiry from cache response
        cache_expiry = None
        if hasattr(cache, "expire_time") and cache.expire_time:
            cache_expiry = cache.expire_time.isoformat()

        metadata["context_cache_name"] = cache.name
        metadata["context_cache_fingerprint"] = current_fingerprint
        metadata["context_cache_expiry"] = cache_expiry
        logger.debug(f"Created new cache: {cache.name} (fingerprint: {current_fingerprint})")
        return cache.name, metadata

    except Exception as e:
        logger.debug(f"Failed to create cache (will proceed without): {e}")
        metadata["context_cache_name"] = None
        metadata["context_cache_fingerprint"] = current_fingerprint
        metadata["context_cache_expiry"] = None
        return None, metadata

