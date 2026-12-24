"""Tell Plex about every subtitle Omnisub writes, without ever slowing an export down.

``request_refresh(path)`` is called wherever a subtitle lands next to a video (the export
formatter, the export-retry lane, the Autopilot). Paths are collected for a short window and
then handed to Plex in one pass on a background thread: one scan per library section (a
partial scan of the folder when only one folder of the section changed, the common parent
when several did, the whole section when the parent is the section root). A season of
episodes finishing within the window costs Plex one scan, and a Plex that is down costs
nothing but a log line.

Nothing here raises to callers.
"""

from concurrent.futures import ThreadPoolExecutor
import logging
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

from utils import storage

logger = logging.getLogger(__name__)

DEBOUNCE_SECONDS = 30.0
_MAX_FLUSH_WORKERS = 3


def _normalize_mappings(mappings: Any) -> Tuple[Tuple[str, str], ...]:
    if not mappings:
        return ()
    out: List[Tuple[str, str]] = []
    for m in mappings:
        if isinstance(m, dict):
            out.append(((m.get("local") or "").strip(), (m.get("remote") or "").strip()))
    return tuple(out)


def _config_fingerprint(cfg: Dict[str, Any]) -> Tuple[Any, ...]:
    mappings = cfg.get("plex_path_mappings") or cfg.get("arr_path_mappings") or []
    return (
        bool(cfg.get("plex_refresh_enabled", False)),
        (cfg.get("plex_url") or "http://localhost:32400").strip(),
        (cfg.get("plex_token") or "").strip(),
        bool(cfg.get("jellyfin_refresh_enabled", False)),
        (cfg.get("jellyfin_url") or "http://localhost:8096").strip(),
        (cfg.get("jellyfin_api_key") or "").strip(),
        bool(cfg.get("emby_refresh_enabled", False)),
        (cfg.get("emby_url") or "http://localhost:8096").strip(),
        (cfg.get("emby_api_key") or "").strip(),
        _normalize_mappings(mappings),
    )


def _close_clients(clients: List[Any]) -> None:
    for client in clients:
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass


def _refresh_one_client(client: Any, paths: List[str]) -> Tuple[bool, Optional[str]]:
    try:
        ok = bool(client.refresh_paths(paths))
        if not ok:
            return False, getattr(client, "last_error", None)
        return True, None
    except Exception as e:
        logger.warning(f"Plex refresh failed: {e}")
        return False, str(e)


class PlexRefresher:
    def __init__(self, delay: float = DEBOUNCE_SECONDS,
                 config_provider: Optional[Callable[[], Dict]] = None,
                 client_factory: Optional[Callable[[Dict], Any]] = None):
        """``delay`` <= 0 refreshes inside ``request`` (tests); otherwise on a timer thread."""
        self.delay = delay
        self._config_provider = config_provider or storage.load_global_config
        self._client_factory = client_factory
        self._lock = threading.Lock()
        self._client_lock = threading.Lock()
        self._cached_key: Optional[Tuple[Any, ...]] = None
        self._cached_clients: List[Any] = []
        self._pending: Dict[str, None] = {}   # an ordered set of paths
        self._timer: Optional[threading.Timer] = None
        self._state: Dict[str, Any] = {"ok": None, "error": None}

    @property
    def state(self) -> Dict[str, Any]:
        """Outcome of the last refresh: ``{"ok": True|False|None, "error": str|None}``."""
        return dict(self._state)

    def close(self) -> None:
        """Close any cached media server clients."""
        with self._client_lock:
            old_clients, self._cached_clients = self._cached_clients, []
            self._cached_key = None
        _close_clients(old_clients)

    def _clients(self) -> List[Any]:
        cfg = self._config_provider() or {}
        if self._client_factory is not None:
            client = self._client_factory(cfg)
            return [client] if client is not None else []
        from services.autopilot.plex import plex_from_config
        from services.autopilot.jellyfin import emby_from_config, jellyfin_from_config
        cache_key = (
            _config_fingerprint(cfg),
            plex_from_config,
            jellyfin_from_config,
            emby_from_config,
        )
        old_clients: List[Any] = []
        with self._client_lock:
            if cache_key == self._cached_key:
                return list(self._cached_clients)
            clients = [plex_from_config(cfg), jellyfin_from_config(cfg), emby_from_config(cfg)]
            active = [c for c in clients if c is not None]
            old_clients, self._cached_clients = self._cached_clients, active
            self._cached_key = cache_key
            result = list(active)
        if old_clients:
            _close_clients(old_clients)
        return result

    def request(self, path) -> bool:
        """Queue ``path`` (a subtitle file or its folder) for the next refresh. True when queued."""
        try:
            if not path or not self._clients():
                return False
            with self._lock:
                self._pending[str(path)] = None
                if self.delay > 0 and self._timer is None:
                    self._timer = threading.Timer(self.delay, self.flush)
                    self._timer.daemon = True
                    self._timer.start()
                    return True
            if self.delay <= 0:
                self.flush()
            return True
        except Exception as e:
            logger.warning(f"Could not queue a Plex refresh for '{path}': {e}")
            return False

    def flush(self) -> None:
        """Refresh enabled media servers for everything collected so far (blocking)."""
        with self._lock:
            paths: List[str] = list(self._pending)
            self._pending.clear()
            timer, self._timer = self._timer, None
        if timer is not None and timer is not threading.current_thread():
            timer.cancel()
        if not paths:
            return
        try:
            clients = self._clients()
            if not clients:
                return
            if len(clients) == 1:
                results = [_refresh_one_client(clients[0], paths)]
            else:
                with ThreadPoolExecutor(max_workers=min(_MAX_FLUSH_WORKERS, len(clients))) as pool:
                    futures = [pool.submit(_refresh_one_client, client, paths) for client in clients]
                    results = [f.result() for f in futures]
            all_ok = True
            first_error: Optional[str] = None
            for ok, err in results:
                if not ok:
                    all_ok = False
                    if first_error is None:
                        first_error = err
            self._state = {"ok": all_ok, "error": None if all_ok else first_error}
        except Exception as e:
            self._state = {"ok": False, "error": str(e)}
            logger.warning(f"Plex refresh failed: {e}")


_refresher: Optional[PlexRefresher] = None


def get_refresher() -> PlexRefresher:
    global _refresher
    if _refresher is None:
        _refresher = PlexRefresher()
    return _refresher


def set_refresher(refresher: Optional[PlexRefresher]) -> None:
    """Install the process's refresher (tests); ``None`` makes the next ``get_refresher`` build a new one."""
    global _refresher
    _refresher = refresher


def request_refresh(path) -> bool:
    """Ask for a Plex scan of the folder of ``path``; debounced, non-blocking, never raises."""
    return get_refresher().request(path)
