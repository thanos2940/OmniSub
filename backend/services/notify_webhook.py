"""Notifications besides Discord: one webhook URL (``notify_webhook_url``) that gets every event Discord gets.

``notify_webhook_format``:
* ``json`` (default): ``{"app", "version", "event", "title", "message", "time", "details": {...}}``. Gotify, Home
  Assistant, n8n and Node-RED read ``title`` and ``message`` as they are.
* ``text``: the message as plain text with the title in a ``Title`` header, the way ntfy publishes it.

Never raises: a notification that cannot be delivered is logged and dropped.
"""
import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

import httpx

from utils import storage
from utils.url_validation import (
    create_safe_async_http_client,
    create_safe_http_client,
    validate_outbound_url,
)

logger = logging.getLogger("omnisub.notify_webhook")
TIMEOUT = 10.0


def _target(config: Optional[Dict] = None) -> Tuple[str, str]:
    cfg = config if config is not None else storage.load_global_config()
    url = str(cfg.get("notify_webhook_url") or "").strip()
    fmt = str(cfg.get("notify_webhook_format") or "json").strip().lower()
    return url, ("text" if fmt == "text" else "json")


def request_for(event: str, title: str, message: str, details: Optional[Dict[str, Any]], fmt: str) -> Dict[str, Any]:
    """The httpx keyword arguments of the POST for one event."""
    if fmt == "text":
        body = message or title
        safe_title = " ".join(str(title or "Omnisub").split())[:200]
        return {"content": body.encode("utf-8"),
                "headers": {"Title": safe_title.encode("ascii", "ignore").decode() or "Omnisub",
                            "Tags": event, "Content-Type": "text/plain; charset=utf-8"}}
    from version import __version__
    return {"json": {
        "app": "Omnisub",
        "version": __version__,
        "event": event,
        "title": title,
        "message": message,
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "details": {str(k): (v if isinstance(v, (str, int, float, bool)) or v is None else str(v))
                    for k, v in (details or {}).items()},
    }}


def send_sync(event: str, title: str, message: str, details: Optional[Dict[str, Any]] = None,
              config: Optional[Dict] = None, url: Optional[str] = None, fmt: Optional[str] = None) -> bool:
    """POST one event to the configured webhook (blocking). False when none is set or it failed."""
    try:
        cfg_url, cfg_fmt = _target(config)
        url = (url or cfg_url).strip()
        if not url:
            return False
        url = validate_outbound_url(url, allow_private_lan=True)
        with create_safe_http_client(allow_private_lan=True, timeout=TIMEOUT) as client:
            resp = client.post(url, **request_for(event, title, message, details, fmt or cfg_fmt))
        if resp.status_code >= 400:
            logger.warning("Notification webhook answered %s for '%s'", resp.status_code, event)
            return False
        return True
    except Exception as e:
        logger.warning("Notification webhook failed for '%s': %s", event, e)
        return False


async def send(event: str, title: str, message: str, details: Optional[Dict[str, Any]] = None,
               config: Optional[Dict] = None) -> bool:
    """The same, without blocking the event loop."""
    try:
        url, fmt = _target(config)
        if not url:
            return False
        url = await asyncio.to_thread(validate_outbound_url, url, allow_private_lan=True)
        async with create_safe_async_http_client(allow_private_lan=True, timeout=TIMEOUT) as client:
            resp = await client.post(url, **request_for(event, title, message, details, fmt))
        if resp.status_code >= 400:
            logger.warning("Notification webhook answered %s for '%s'", resp.status_code, event)
            return False
        return True
    except Exception as e:
        logger.warning("Notification webhook failed for '%s': %s", event, e)
        return False
