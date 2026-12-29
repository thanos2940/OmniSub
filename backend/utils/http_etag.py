"""
Shared weak-ETag and HTTP 304 conditional-GET helpers for polled API routers.
"""
import hashlib
import json
import re
from typing import Any, Iterable, Optional

from fastapi import Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

_ETAG_TOKEN_RE = re.compile(r'(?:W/)?"[^"]*"|\*')


def make_weak_etag(token: str) -> str:
    """Format a token as a weak HTTP ETag (``W/"..."``)."""
    return f'W/"{token}"'


def _build_exclusion_tree(exclude_keys: Iterable[str]) -> dict:
    tree: dict = {}
    for key in exclude_keys:
        if not key:
            continue
        parts = key.split(".")
        node = tree
        for part in parts[:-1]:
            existing = node.get(part)
            if existing is True:
                node = None
                break
            if existing is None:
                existing = {}
                node[part] = existing
            node = existing
        if node is not None:
            node[parts[-1]] = True
    return tree


def _strip_excluded(value: Any, tree: dict) -> Any:
    if not isinstance(value, dict):
        return value
    result = None
    for k, sub in tree.items():
        if k not in value:
            continue
        if sub is True:
            if result is None:
                result = dict(value)
            result.pop(k, None)
        elif isinstance(value[k], dict):
            stripped_child = _strip_excluded(value[k], sub)
            if stripped_child is not value[k]:
                if result is None:
                    result = dict(value)
                result[k] = stripped_child
    return value if result is None else result


def etag_from_payload(
    payload: Any,
    *,
    exclude_keys: Optional[Iterable[str]] = None,
) -> str:
    """Compute a deterministic weak ETag from a JSON-serializable payload.

    When ``exclude_keys`` is supplied and ``payload`` is a dict, those keys
    (top-level or dotted nested paths such as ``"runner.throughput"``) are
    omitted from the hash input while remaining intact in HTTP 200 responses.
    """
    target = payload
    if exclude_keys and isinstance(payload, dict):
        tree = _build_exclusion_tree(exclude_keys)
        if tree:
            target = _strip_excluded(payload, tree)
    canonical = json.dumps(target, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
    return make_weak_etag(digest)


def _weak_opaque(tag: str) -> str:
    s = tag.strip()
    if s.startswith("W/"):
        return s[2:]
    return s


def etag_matches(if_none_match: Optional[str], etag: str) -> bool:
    """Return True if ``if_none_match`` matches ``etag`` under RFC 9110 weak comparison.

    Supports comma-separated tag lists, ``*``, and weak/strong tag comparison.
    """
    if not if_none_match or not etag:
        return False
    target = _weak_opaque(etag)
    for candidate in _ETAG_TOKEN_RE.findall(if_none_match):
        if candidate == "*":
            return True
        if _weak_opaque(candidate) == target:
            return True
    return False


def conditional_json_response(
    request: Optional[Request],
    payload: Any,
    *,
    etag: Optional[str] = None,
    exclude_keys: Optional[Iterable[str]] = None,
) -> Any:
    """Return HTTP 304 when ``If-None-Match`` matches, else HTTP 200 JSON with ``ETag``.

    When ``request`` is ``None`` (direct Python invocation outside FastAPI), returns
    ``payload`` unchanged so direct callers keep receiving the raw payload.
    """
    if request is None:
        return payload
    if etag is not None and etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers={"ETag": etag})
    # What FastAPI does for a route that returns a plain value: datetimes, paths, sets and models become JSON.
    payload = jsonable_encoder(payload)
    tag = etag if etag is not None else etag_from_payload(payload, exclude_keys=exclude_keys)
    if etag_matches(request.headers.get("if-none-match"), tag):
        return Response(status_code=304, headers={"ETag": tag})
    return JSONResponse(content=payload, headers={"ETag": tag})
