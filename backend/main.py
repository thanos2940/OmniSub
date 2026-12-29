"""
Omnisub API - Subtitle Translation Platform

FastAPI backend providing endpoints for project management, glossary creation,
and AI-powered subtitle translation using ADK agents.
"""

import os
import asyncio
import logging
import time
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional, Tuple
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from dotenv import load_dotenv

load_dotenv(dotenv_path=Path(__file__).parent.parent / '.env')

from utils import storage
from utils.rate_limiter import batch_per_model_rate_limiter, per_model_rate_limiter
from utils.auth import generate_api_key, generate_webhook_secret
from utils.spa import install_spa
from utils.url_base import UrlBaseMiddleware, safe_url_base
from version import __version__
from routers.settings import has_api_key

from routers import (
    activity,
    auth,
    projects,
    episodes,
    settings,
    glossary_context,
    pipeline,
    integrations,
    review,
    translation_memory,
    characters,
    summaries,
    queue,
    jobs,
    health,
    dashboard,
    blacklist,
    consistency,
    source_subs,
    setup,
    embedded,
    system,
    backup,
    webhooks,
    agent,
    on_demand,
    autopilot,
    universes,
)

# Configure logging with bounded RotatingFileHandler (INT-P1-05)
from logging.handlers import RotatingFileHandler
from utils.paths import DATA_DIR

log_format = '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
logging.basicConfig(level=logging.INFO, format=log_format)

try:
    logs_dir = DATA_DIR / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    app_log_file = logs_dir / "omnisub.log"
    root_logger = logging.getLogger()
    if not any(isinstance(h, RotatingFileHandler) for h in root_logger.handlers):
        file_handler = RotatingFileHandler(
            str(app_log_file),
            maxBytes=10 * 1024 * 1024,  # 10MB
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(logging.Formatter(log_format))
        file_handler.setLevel(logging.INFO)
        root_logger.addHandler(file_handler)
except Exception as e:
    logging.getLogger("omnisub.main").warning(f"Could not initialize RotatingFileHandler: {e}")

logger = logging.getLogger("omnisub.main")

_scheduled_sync_task: Optional[asyncio.Task] = None
_maintenance_task: Optional[asyncio.Task] = None
_batch_task: Optional[asyncio.Task] = None
_auto_update_task: Optional[asyncio.Task] = None
_review_warm_task: Optional[asyncio.Task] = None

SHUTDOWN_TIMEOUT_SECONDS = 10.0


async def _run_clean_shutdown(deadline_seconds: float = SHUTDOWN_TIMEOUT_SECONDS) -> Dict[str, Any]:
    """Bounded, ordered application shutdown.

    Order:
    1. Stop intake (work_hold, update_service, autopilot stop + store close).
    2. Signal worker + agent_runner, kill active CLI children, cancel background loops,
       and concurrently await/join all tasks and lane threads within the bounded deadline.
       (Uses ``agent_runner.shutdown_all`` — never ``stop()`` — so ``enabled`` stays intact.)
    3. Requeue any remaining interrupted model-worker rows in SQL (``MAX(0, attempts - 1)``),
       leaving agent claims untouched so the runner resumes them on startup.
    4. Drain background cache deletes, flush rate limiters, and close/checkpoint stores.
    5. Close shared HTTPX / Gemini clients and shut down executors.
    """
    global _scheduled_sync_task, _maintenance_task, _batch_task, _auto_update_task, _review_warm_task

    deadline = time.monotonic() + max(0.1, float(deadline_seconds))

    def _remaining(cap: Optional[float] = None) -> float:
        rem = max(0.0, deadline - time.monotonic())
        return min(rem, cap) if cap is not None else rem

    summary: Dict[str, Any] = {
        "bg_tasks_stopped": True,
        "worker_stopped": True,
        "runner_stopped": True,
        "requeued_items": 0,
    }

    hold_token: Optional[int] = None
    try:
        from services import work_hold
        hold_token = work_hold.hold("Server shutting down")
    except Exception:
        hold_token = None

    try:
        # 1. Stop intake: cancel pending idle-update holds and stop autopilot (which closes its store).
        try:
            from services.update_service import update_service
            update_service.shutdown()
        except Exception:
            pass

        try:
            from services.autopilot.service import get_service as get_autopilot
            await asyncio.wait_for(get_autopilot().stop(), timeout=max(0.2, _remaining(3.0)))
        except Exception as e:
            logger.warning(f"Autopilot stop failed (non-critical): {e}")

        # 2. Cancel background loop tasks and stop worker + agent_runner in parallel within one budget.
        bg_tasks = []
        for task in (
            _scheduled_sync_task,
            _maintenance_task,
            _batch_task,
            _auto_update_task,
            _review_warm_task,
        ):
            if task is not None and not task.done():
                task.cancel()
                bg_tasks.append(task)
        _scheduled_sync_task = None
        _maintenance_task = None
        _batch_task = None
        _auto_update_task = None
        _review_warm_task = None

        join_budget = max(0.2, _remaining(max(0.2, deadline_seconds * 0.6)))

        async def _await_bg_tasks() -> bool:
            if not bg_tasks:
                return True
            done, pending = await asyncio.wait(bg_tasks, timeout=join_budget)
            for t in done:
                if not t.cancelled():
                    try:
                        t.exception()
                    except Exception:
                        pass
            if pending:
                logger.warning(
                    f"Shutdown timed out waiting for {len(pending)} background loop task(s) "
                    f"after {join_budget:.1f}s."
                )
                return False
            return True

        async def _stop_worker() -> bool:
            try:
                from services.background_worker import worker
                return bool(await worker.stop_async(timeout=join_budget))
            except Exception as e:
                logger.warning(f"Background worker shutdown failed (non-critical): {e}")
                return False

        async def _stop_runner() -> bool:
            try:
                from services import agent_runner
                return bool(await asyncio.to_thread(agent_runner.shutdown_all, timeout=join_budget))
            except Exception as e:
                logger.warning(f"Agent runner shutdown failed (non-critical): {e}")
                return False

        bg_ok, worker_ok, runner_ok = await asyncio.gather(
            _await_bg_tasks(),
            _stop_worker(),
            _stop_runner(),
        )
        summary["bg_tasks_stopped"] = bg_ok
        summary["worker_stopped"] = worker_ok
        summary["runner_stopped"] = runner_ok

        # 3. Requeue any remaining interrupted model-worker rows atomically in SQL
        #    (leaving agent claims untouched so the runner resumes them on startup).
        try:
            from utils.translation_queue import TranslationQueue
            summary["requeued_items"] = await asyncio.to_thread(
                TranslationQueue().requeue_interrupted_running
            )
        except Exception as e:
            logger.warning(f"Interrupted queue requeue failed (non-critical): {e}")

        # 4. Drain background cache deletes, flush debounced rate limiters, and close stores.
        try:
            from utils.cache_manager import drain_background_cache_deletes
            await drain_background_cache_deletes(
                timeout=max(0.1, _remaining(2.0)),
                shutdown_executor=True,
            )
        except Exception as e:
            logger.debug(f"Background cache delete drain failed (non-critical): {e}")

        try:
            per_model_rate_limiter.flush()
        except Exception:
            pass
        try:
            batch_per_model_rate_limiter.flush()
        except Exception:
            pass

        try:
            from utils.translation_queue import TranslationQueue
            await asyncio.to_thread(TranslationQueue().close)
            TranslationQueue._close_thread_connections()
        except Exception as e:
            logger.debug(f"Closing translation queue store failed (non-critical): {e}")

        try:
            from utils import metadata_index
            metadata_index._close_thread_connection()
        except Exception:
            pass

        # 5. Close shared HTTPX / Gemini clients and shut down executors AFTER tasks have drained.
        try:
            from utils.gemini_clients import close_shared_clients
            await close_shared_clients(timeout=max(0.2, _remaining(2.0)))
        except Exception as e:
            logger.debug(f"Closing the Gemini clients failed (non-critical): {e}")

        try:
            from integrations.sonarr import close_client as close_sonarr_client
            await asyncio.wait_for(close_sonarr_client(), timeout=max(0.2, _remaining(1.5)))
        except Exception:
            pass
        try:
            from integrations.radarr import close_client as close_radarr_client
            await asyncio.wait_for(close_radarr_client(), timeout=max(0.2, _remaining(1.5)))
        except Exception:
            pass

        try:
            from utils.executors import shutdown_executors
            shutdown_executors(wait=False, cancel_futures=True)
        except Exception:
            pass
    finally:
        if hold_token is not None:
            try:
                from services import work_hold
                work_hold.release(hold_token)
            except Exception:
                pass

    return summary


async def _auto_update_tick() -> None:
    """One scheduled check: with automatic updates on, an update that is found is installed at the first moment
    nothing is in progress (update_service.request_update_when_idle), not at the next check."""
    from services.update_service import update_service
    if not storage.load_global_config().get("auto_update_enabled", False):
        return
    status = await update_service.check_for_updates(force=True)
    if status.get("update_available"):
        answer = update_service.request_update_when_idle(source="scheduled check",
                                                         commit=status.get("latest_commit") or "")
        logger.info(f"Auto-update: an update is available on {status.get('branch')}. {answer['message']}")


async def _auto_update_loop():
    """Periodically poll GitHub for updates when auto_update_enabled is True."""
    while True:
        try:
            config = storage.load_global_config()
            interval_hours = max(1, config.get("auto_update_interval_hours", 6))
            # Sleep in 60s increments to react promptly to shutdown or interval changes
            sleep_seconds = interval_hours * 3600
            for _ in range(int(sleep_seconds // 60)):
                await asyncio.sleep(60)
            await _auto_update_tick()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.warning(f"Auto-update loop error (non-critical): {e}")
            await asyncio.sleep(600)


async def _batch_loop():
    """Drain BACKLOG items via the Gemini Batch API when enabled (Plan 01)."""
    from services.batch_translator import batch_translator
    from utils.rate_limiter import DailyLimitExhausted
    while True:
        try:
            config = storage.load_global_config()
            if config.get("batch_api_enabled", False):
                await batch_translator.run_once(config)
                await asyncio.sleep(30)
            else:
                await asyncio.sleep(60)
        except asyncio.CancelledError:
            break
        except DailyLimitExhausted as e:
            logger.warning(f"Batch loop paused by daily limit: {e}")
            await asyncio.sleep(120)
        except Exception as e:
            logger.error(f"Batch loop error (non-critical): {e}", exc_info=True)
            await asyncio.sleep(120)


async def _maintenance_loop():
    """Periodic housekeeping: evict old in-memory jobs, prune telemetry and finished agent workspaces."""
    import time as _time
    from utils.jobs_manager import evict_old_jobs
    pruned_at = float("-inf")   # the first tick (3 min after start) prunes
    while True:
        try:
            await asyncio.sleep(180)
            config = storage.load_global_config()
            removed = evict_old_jobs(
                max_age_seconds=config.get("job_retention_seconds", 1800),
                max_jobs=config.get("job_registry_max", 500),
            )
            if removed:
                logger.info(f"Maintenance: evicted {removed} old in-memory job(s)")
            # Prune old telemetry rows (v2 D8) — cheap, bounded.
            try:
                from utils import telemetry
                telemetry.prune(max_age_days=90)
            except Exception:
                pass
            # Flush any debounced rate-limiter state to disk without blocking the event loop.
            try:
                await asyncio.to_thread(per_model_rate_limiter.flush)
            except Exception:
                pass
            try:
                await asyncio.to_thread(batch_per_model_rate_limiter.flush)
            except Exception:
                pass
            # A runner that stopped on an error is started again after a while (agent_runner.recover).
            try:
                from services import agent_runner
                await asyncio.to_thread(agent_runner.recover)
            except Exception:
                pass
            # Workspaces of finished episodes (each a copy of the episode and the show's glossary), hourly.
            if _time.monotonic() - pruned_at >= 3600:
                pruned_at = _time.monotonic()
                try:
                    from services.agent_task_service import agent_task_service
                    await asyncio.to_thread(agent_task_service.prune_closed_workspaces)
                except Exception as e:
                    logger.warning(f"Pruning finished agent workspaces failed (non-critical): {e}")
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.warning(f"Maintenance loop error (non-critical): {e}")


async def _scheduled_arr_sync_loop():
    """Background loop that keeps the library fresh from Sonarr/Radarr at the configured interval.

    It never queues translations: the Autopilot (its backlog mode) or an explicit "Translate
    missing" does that.
    """
    from routers.integrations import _build_arr_engine

    while True:
        try:
            config = storage.load_global_config()
            interval_minutes = config.get("arr_sync_interval", 0)
            sonarr_ok = config.get("sonarr_enabled") and config.get("sonarr_api_key")
            radarr_ok = config.get("radarr_enabled") and config.get("radarr_api_key")

            if interval_minutes <= 0 or (not sonarr_ok and not radarr_ok):
                await asyncio.sleep(60)
                continue

            await asyncio.sleep(interval_minutes * 60)

            config = storage.load_global_config()
            engine = _build_arr_engine(config)
            result = await engine.full_sync()
            logger.info(
                f"Scheduled arr sync complete: "
                f"{result.new_projects} new, {result.new_episodes} episodes"
            )

            # Ensure the metadata index is populated after a sync (Plan 03) — off the event loop.
            # Storage helpers already maintain episodes_index incrementally on every write.
            try:
                from utils import metadata_index
                await asyncio.to_thread(metadata_index.ensure_populated)
            except Exception:
                pass

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Scheduled arr sync error: {e}", exc_info=True)
            await asyncio.sleep(300)


def _quiet_client_disconnects(loop, context):
    """Loop exception handler that drops Windows' report of a client hanging up.

    The proactor event loop logs a client that closed its connection mid-response
    (a browser tab closed, MorpiceHub giving up on a slow call) as an ERROR with a
    traceback from _call_connection_lost. Nothing is wrong and nothing can be done
    about it; everything else goes to the default handler unchanged.
    """
    exc = context.get("exception")
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError)) and \
            "_call_connection_lost" in str(context.get("message", "")):
        logger.debug(f"Client disconnected mid-connection: {exc}")
        return
    loop.default_exception_handler(context)


def _listen_port() -> Optional[int]:
    """The port this process serves on, for the instance lock's note (best effort)."""
    import sys as _sys
    argv = _sys.argv
    for flag in ("--port",):
        if flag in argv:
            try:
                return int(argv[argv.index(flag) + 1])
            except (IndexError, ValueError):
                return None
    try:
        from utils.env_names import env
        return int(env("PORT") or 0) or None
    except ValueError:
        return None


@asynccontextmanager
async def lifespan(app: FastAPI):
    asyncio.get_running_loop().set_exception_handler(_quiet_client_disconnects)

    # One Omnisub process per data folder, however it was started: a second one would run a second
    # translation runner, worker and autopilot on the same queue (utils/instance_lock.py).
    from utils import instance_lock
    from utils.paths import DATA_DIR as _DATA_DIR
    if not instance_lock.acquire(_DATA_DIR, port=_listen_port()):
        logger.error(f"Another Omnisub process ({instance_lock.describe_holder(_DATA_DIR)}) already runs for the data "
                     f"folder {_DATA_DIR}. This one does not start; stop the other first.")
        raise SystemExit(3)

    # Startup tasks
    if not hasattr(storage, "GLOBAL_CONFIG"):
        from utils.storage_modules.config_store import GLOBAL_CONFIG, load_config_and_state
        storage.GLOBAL_CONFIG = GLOBAL_CONFIG
        storage.load_config_and_state = load_config_and_state

    if not storage.GLOBAL_CONFIG:
        storage.load_config_and_state()

    # Load API key from config.json if not present in environment
    if not os.environ.get("GOOGLE_API_KEY"):
        try:
            from routers.settings import get_api_key
            key = get_api_key()
            if key:
                os.environ["GOOGLE_API_KEY"] = key
                logger.info("Loaded GOOGLE_API_KEY from config.json")
        except Exception as e:
            logger.warning(f"Failed to load GOOGLE_API_KEY from config.json: {e}")

    # Generate the API key and webhook secret on first boot (idempotent): the web app gets the key at login,
    # scripts and MorpiceHub send it, Sonarr/Radarr webhooks carry the token.
    try:
        _cfg = storage.load_global_config()
        _updates = {}
        if not _cfg.get("api_key"):
            _updates["api_key"] = generate_api_key()
        if not _cfg.get("webhook_secret"):
            _updates["webhook_secret"] = generate_webhook_secret()
        if _updates:
            storage.save_global_config(_updates)
            logger.info(f"Generated missing secret(s) on first boot: {sorted(_updates.keys())}")
        from utils.auth import credentials_set
        if not credentials_set(_cfg):
            logger.warning(
                "No login exists yet: the first person to open the web app creates it, and until then nothing "
                "else is reachable. Open it now to set your username and password."
            )
    except Exception as e:
        logger.warning(f"Auth secret bootstrap skipped (non-critical): {e}")

    # One-time settings changes of new versions (utils/config_migrations.py).
    try:
        from utils.config_migrations import apply_config_migrations
        apply_config_migrations()
    except Exception as e:
        logger.warning(f"Config migrations skipped (non-critical): {e}")

    # Setup-wizard migration: an install that already has a real config (a
    # Gemini key, or Sonarr/Radarr credentials) predates the wizard and should
    # never see it — only a genuinely empty config.json goes through first-run.
    try:
        raw = storage._load_raw_config()
        if not raw.get("setup_completed"):
            already_configured = bool(
                raw.get("api_key_obfuscated")
                or raw.get("sonarr_api_key")
                or raw.get("radarr_api_key")
            )
            if already_configured:
                storage.save_global_config({"setup_completed": True})
                logger.info("Setup wizard: existing install detected, marking setup_completed")
    except Exception as e:
        logger.warning(f"Setup-wizard migration skipped (non-critical): {e}")

    # Recover any queue items orphaned in 'running' by a previous crash/restart
    try:
        from utils.translation_queue import TranslationQueue
        recovered = TranslationQueue().reset_orphaned_running()
        if recovered:
            logger.info(f"Recovered {recovered} orphaned 'running' queue item(s) → pending")
    except Exception as e:
        logger.warning(f"Orphaned-running recovery skipped (non-critical): {e}")
    # Jobs of the previous process can never finish: close their history rows so clients see a final state.
    try:
        from utils.jobs_manager import mark_stale_history
        stale = mark_stale_history()
        if stale:
            logger.info(f"Closed {stale} job(s) left unfinished by the previous process")
    except Exception as e:
        logger.warning(f"Stale job sweep skipped (non-critical): {e}")

    # Backfill the metadata index from files if empty (Plan 03).
    # Runs in a thread — both the check and any backfill must never block the event loop.
    try:
        from utils import metadata_index
        n = await asyncio.to_thread(metadata_index.ensure_populated)
        if n:
            logger.info(f"metadata_index: backfilled {n} episode(s)")
    except Exception as e:
        logger.warning(f"metadata_index backfill skipped (non-critical): {e}")

    global _scheduled_sync_task, _maintenance_task, _batch_task, _auto_update_task, _review_warm_task
    try:
        from utils.event_broadcaster import broadcaster
        broadcaster.set_event_loop(asyncio.get_running_loop())
    except Exception:
        pass

    _scheduled_sync_task = asyncio.create_task(_scheduled_arr_sync_loop())
    _maintenance_task = asyncio.create_task(_maintenance_loop())
    _batch_task = asyncio.create_task(_batch_loop())
    _auto_update_task = asyncio.create_task(_auto_update_loop())

    # Warm the global review-queue cache in the background (off the event loop) so the
    # TopBar badge / Review page don't trigger a cold full-library scan on first poll.
    try:
        from routers.review import warm_global_review_cache
        _review_warm_task = asyncio.create_task(warm_global_review_cache())
    except Exception as e:
        logger.warning(f"review cache warm skipped (non-critical): {e}")

    # Start background translation worker
    from services.background_worker import worker
    worker.start()

    # Resume the direct agent runner if it was on when Omnisub last stopped
    try:
        from services import agent_runner
        await asyncio.to_thread(agent_runner.autostart)
    except Exception as e:
        logger.warning(f"Agent runner resume skipped (non-critical): {e}")

    # Autopilot: follows Sonarr/Radarr and queues Greek subtitles (idles while autopilot_enabled is off)
    try:
        from services.autopilot.service import get_service as get_autopilot
        await get_autopilot().start()
    except Exception as e:
        logger.error(f"Autopilot failed to start (non-critical): {e}", exc_info=True)

    yield

    # Shutdown tasks (bounded, ordered clean teardown)
    await _run_clean_shutdown(deadline_seconds=SHUTDOWN_TIMEOUT_SECONDS)


app = FastAPI(title="Omnisub API", version=__version__, lifespan=lifespan)

# CORS: the built web app is served by this process (same origin), so it needs no CORS at all. Other
# origins get in only when listed in ``cors_allow_origins``; without that setting only the Vite dev server
# on this machine may call the API. A wildcard would let any web page the user happens to open read and
# change a server without a login (sonarr keys, settings, the queue): the browser runs that page's
# requests against localhost or the LAN.
DEV_ORIGINS = ["http://localhost:5173", "http://127.0.0.1:5173", "http://localhost:4173", "http://127.0.0.1:4173"]
_cors_origins = [o for o in (storage.load_global_config().get("cors_allow_origins") or []) if isinstance(o, str)]
_allowed_origins = set(_cors_origins or DEV_ORIGINS)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins or DEV_ORIGINS,
    allow_credentials=bool(_cors_origins),
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["ETag"],   # the editor reads it for its save-conflict check
)

_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_ORIGIN_SCHEME_MAP = {"http": "http", "https": "https", "ws": "http", "wss": "https"}
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _parse_origin(origin: str) -> Optional[Tuple[str, str, int]]:
    """Normalize an HTTP(S)/WS(S) origin string to ``(scheme, hostname, port)``.

    Returns ``None`` for ``null``, empty, or malformed origins (including any
    path, query, fragment, userinfo, non-HTTP(S) scheme, or invalid port).
    """
    if not origin or not isinstance(origin, str):
        return None
    raw = origin.strip()
    if not raw or raw.lower() == "null":
        return None
    try:
        parsed = urlsplit(raw)
        scheme = _ORIGIN_SCHEME_MAP.get(parsed.scheme.lower())
        if not scheme or not parsed.hostname:
            return None
        if parsed.path or parsed.query or parsed.fragment or parsed.username is not None or parsed.password is not None:
            return None
        port = parsed.port if parsed.port is not None else _DEFAULT_PORTS[scheme]
    except ValueError:
        return None
    return (scheme, parsed.hostname.lower(), port)


def _cross_site(headers, url=None) -> bool:
    """True when a browser request comes from an untrusted origin or cross-site context.

    Checks both Fetch Metadata (``Sec-Fetch-Site``) and the ``Origin`` header:
    - Requests omitting both ``Origin`` and ``Sec-Fetch-Site`` (server-to-server callers such as
      Sonarr, Radarr, MorpiceHub, curl) are never refused.
    - When ``Origin`` is present, it must either be in ``_allowed_origins`` or match the request's
      own normalized origin (scheme, host, port). ``Origin: null`` and malformed origins are refused.
    - ``Sec-Fetch-Site: cross-site`` is refused unless ``Origin`` is in ``_allowed_origins``.
    - ``Sec-Fetch-Site: same-origin`` with a well-formed Origin is allowed even when Host differs
      (a reverse proxy that rewrites Host).
    """
    fetch_site = (headers.get("sec-fetch-site") or "").strip().lower()
    raw_origin = headers.get("origin")
    if raw_origin is None:
        return fetch_site == "cross-site"

    raw_origin = raw_origin.strip()
    parsed_origin = _parse_origin(raw_origin)
    if raw_origin in _allowed_origins or (
        parsed_origin is not None and any(_parse_origin(allowed) == parsed_origin for allowed in _allowed_origins)
    ):
        return False

    if fetch_site == "cross-site" or parsed_origin is None:
        return True

    # A page cannot forge Fetch Metadata, so a browser's own "same-origin" is trusted as is. This keeps
    # the UI working behind a reverse proxy that rewrites Host (nginx's default proxy_set_header Host
    # $proxy_host), where Origin is the public address and Host the upstream one. The Origin/Host
    # comparison below covers browsers that send no Sec-Fetch-Site.
    if fetch_site == "same-origin":
        return False

    raw_scheme = (getattr(url, "scheme", None) or "http").lower()
    scheme = _ORIGIN_SCHEME_MAP.get(raw_scheme, "http")
    host = (headers.get("host") or getattr(url, "netloc", None) or "").strip()
    if not host:
        return True

    target = _parse_origin(f"{scheme}://{host}")
    if target is not None and parsed_origin == target:
        return False

    # Reverse proxies terminating TLS may forward plain HTTP to Uvicorn while preserving Host.
    # Allow an HTTPS Origin matching the same Host (never allow HTTP -> HTTPS downgrade).
    if scheme == "http" and parsed_origin[0] == "https":
        https_target = _parse_origin(f"https://{host}")
        if https_target is not None and parsed_origin == https_target:
            return False

    return True


@app.middleware("http")
async def refuse_cross_site_writes(request: Request, call_next):
    """CSRF guard: a page on another site must not change anything here, even without auth (a request
    without custom headers or a JSON body gets no CORS preflight, so CORS alone cannot stop it)."""
    if request.method in _UNSAFE_METHODS and _cross_site(request.headers, request.url):
        return JSONResponse({"detail": "Cross-site request refused."}, status_code=403)
    return await call_next(request)

# Auth gate: every request under a PROTECTED prefix needs the API key (or comes from a local address while
# "not for local addresses" is on), except the small allowlist below. Everything else
# (the built SPA's index.html/JS/CSS, and — in dev — any path Vite would have
# served) stays public: the frontend shell has to be reachable before a user
# has logged in, the same way any self-hosted app's own login page is public.
# Preflight OPTIONS always passes through — it never carries custom headers,
# so gating it would break CORS entirely.
#
# _PROTECTED_PREFIXES is every top-level path segment actually registered by a
# router (verify with: grep -rhoE '@router\.(get|post|put|delete|patch)\("[^"]*"'
# backend/routers/*.py) — keep it in sync when a router adds a new top-level
# prefix; anything NOT in this list is implicitly public (fails safe toward
# "reachable", not toward "protected", so a forgotten entry here is a privacy
# bug, not an RCE — the executable-path/settings/webhook endpoints themselves
# are still individually hardened regardless of this gate).
_PROTECTED_PREFIXES = ("/api/", "/projects", "/jobs", "/integrations", "/rate-limit", "/settings", "/queue")
_DOCS_PATHS = {"/docs", "/openapi.json", "/redoc"}
_AUTH_EXEMPT_PATHS = {"/api/health"} | (_DOCS_PATHS if os.environ.get("OMNISUB_DEBUG") == "1" else set())
# /api/backup/download/<token>: a one-time link minted by the authenticated /api/backup/export-link.
# /api/webhook/<arr> carries the webhook token; /api/webhooks/github carries GitHub's HMAC signature.
_AUTH_EXEMPT_PREFIXES = ("/api/auth/login", "/api/auth/status", "/api/webhook/", "/api/webhooks/github", "/api/backup/download/")
_FIRST_LOGIN_PATH = "/api/auth/credentials"   # open only while no username/password exists yet


@app.middleware("http")
async def require_api_key(request: Request, call_next):
    """Login is always required (utils/auth.py): every protected path needs the API key (the web app has it
    after login), except the few that must work without one. On a fresh install, before any credentials
    exist, the only thing open is creating them."""
    if request.method == "OPTIONS":
        return await call_next(request)
    path = request.url.path
    is_protected = path.startswith(_PROTECTED_PREFIXES) or path in _DOCS_PATHS
    docs_debug_exempt = os.environ.get("OMNISUB_DEBUG") == "1" and path in _DOCS_PATHS
    if is_protected and path not in _AUTH_EXEMPT_PATHS and not docs_debug_exempt \
            and not path.startswith(_AUTH_EXEMPT_PREFIXES):
        from utils import auth as auth_utils
        config = storage.load_global_config()
        client_host = request.client.host if request.client else ""
        if not auth_utils.request_authorized(config, request.headers, client_host):
            first_login = not auth_utils.credentials_set(config)
            if not (first_login and path == _FIRST_LOGIN_PATH and request.method == "POST"):
                return JSONResponse({"detail": "Unauthorized", "credentials_set": not first_login},
                                    status_code=401)

    return await call_next(request)


@app.exception_handler(ValueError)
async def _value_error_handler(request: Request, exc: ValueError):
    """Storage-layer path validation (utils.storage.safe_name / project_dir /
    episode_dir) raises ValueError on unsafe project/episode names; surface that
    as 400 Bad Request instead of an unhandled 500."""
    return JSONResponse({"detail": str(exc)}, status_code=400)

# Register routers
app.include_router(auth.router)
app.include_router(settings.router)
app.include_router(review.router)
app.include_router(projects.router)
app.include_router(episodes.router)
app.include_router(glossary_context.router)
app.include_router(pipeline.router)
app.include_router(integrations.router)
app.include_router(translation_memory.router)
app.include_router(characters.router)
app.include_router(summaries.router)
app.include_router(queue.router)
app.include_router(jobs.router)
app.include_router(activity.router)
app.include_router(health.router)
app.include_router(dashboard.router)
app.include_router(blacklist.router)
app.include_router(consistency.router)
app.include_router(source_subs.router)
app.include_router(setup.router)
app.include_router(embedded.router)
app.include_router(system.router)
app.include_router(backup.router)
app.include_router(webhooks.router)
app.include_router(agent.router)
app.include_router(on_demand.router)
app.include_router(autopilot.router)
app.include_router(universes.router)


@app.get("/api/health")
async def health_check():
    """Liveness check for monitoring and container orchestration. Deliberately
    under /api/ (not bare /health) so the SPA fallback below can own that path
    for the frontend's own Health page instead of losing the route collision."""
    return {
        "status": "healthy",
        "service": "Omnisub API",
        "version": __version__,
        "adk_enabled": True,
        "api_key_configured": has_api_key()
    }


# One-time tickets for the event WebSocket: a browser cannot send the X-Api-Key header there, and a key in the
# URL would end up in reverse-proxy access logs. The web app asks for a ticket (an authenticated call) and opens
# the socket with it; a ticket works once, within a minute.
_WS_TICKETS: Dict[str, float] = {}
_WS_TICKET_SECONDS = 60


@app.post("/api/ws-ticket")
async def ws_ticket():
    import secrets
    import time
    now = time.monotonic()
    for t, expires in list(_WS_TICKETS.items()):
        if expires <= now:
            _WS_TICKETS.pop(t, None)
    ticket = secrets.token_urlsafe(24)
    _WS_TICKETS[ticket] = now + _WS_TICKET_SECONDS
    return {"ticket": ticket, "expires_in": _WS_TICKET_SECONDS}


def _redeem_ws_ticket(ticket: str) -> bool:
    import time
    expires = _WS_TICKETS.pop(ticket, None) if ticket else None
    return expires is not None and expires > time.monotonic()


_WS_IDLE_TIMEOUT_SECONDS = 90.0
_WS_PONG_TIMEOUT_SECONDS = 2.0


@app.websocket("/api/ws")
@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    """Real-time event feed for browser UI (agent submissions, queue updates, disk sync)."""
    from utils.event_broadcaster import broadcaster
    from utils import auth as auth_utils
    if _cross_site(websocket.headers, websocket.url):   # another site's page must not read the event feed
        await websocket.close(code=1008)
        return
    client_host = websocket.client.host if websocket.client else ""
    if not (_redeem_ws_ticket(websocket.query_params.get("ticket", ""))
            or auth_utils.request_authorized(storage.load_global_config(), websocket.headers, client_host,
                                             websocket.query_params.get("apikey", ""))):
        await websocket.close(code=1008)   # the feed names projects and episodes: login required like the API
        return
    await broadcaster.connect(websocket)
    try:
        while True:
            data = await asyncio.wait_for(
                websocket.receive_text(),
                timeout=_WS_IDLE_TIMEOUT_SECONDS,
            )
            if data == "ping":
                await asyncio.wait_for(
                    websocket.send_text("pong"),
                    timeout=_WS_PONG_TIMEOUT_SECONDS,
                )
    except (asyncio.TimeoutError, TimeoutError):
        try:
            await asyncio.wait_for(
                websocket.close(code=1001),
                timeout=_WS_PONG_TIMEOUT_SECONDS,
            )
        except Exception:
            pass
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        broadcaster.disconnect(websocket)


@app.get("/api/events")
@app.get("/api/events/poll")
async def poll_events(since: int = 0, limit: int = 50, request: Request = None):
    """Event stream polling fallback for clients unable to maintain WebSockets."""
    from utils.event_broadcaster import broadcaster
    from utils.http_etag import conditional_json_response, etag_matches, make_weak_etag

    if request is not None:
        if_none_match = request.headers.get("if-none-match")
        if if_none_match:
            current_etag = make_weak_etag(f"events-{since}-{limit}-{broadcaster.latest_id}")
            if etag_matches(if_none_match, current_etag):
                return Response(status_code=304, headers={"ETag": current_etag})

    events, latest_id = broadcaster.get_events_snapshot(since_id=since, limit=limit)
    payload = {
        "events": events,
        "latest_id": latest_id,
    }
    etag = make_weak_etag(f"events-{since}-{limit}-{latest_id}")
    return conditional_json_response(request, payload, etag=etag)


@app.post("/api/sync/disk")
async def sync_all_disk(re_queue_removed: bool = True):
    """Trigger library-wide filesystem disk sync for subtitles and reconcile queue status."""
    from services.disk_sync_service import disk_sync_service
    return await asyncio.to_thread(disk_sync_service.sync_all_projects_disk, re_queue_removed=re_queue_removed)



# Serve the built frontend (backend/static/, populated by the Dockerfile's frontend-builder stage or by
# install.ps1 / the updater) and hand any non-API GET request to it, so React Router's client-side routes
# (e.g. /settings, /health, /project/X) resolve correctly on a hard refresh or direct link. In dev, this
# directory doesn't exist and Vite serves the frontend separately on :5173 — nothing here runs.
_STATIC_DIR = Path(__file__).parent / "static"
# url_base: the path a reverse proxy serves Omnisub under ("/omnisub"; "" = root). Read once at startup.
URL_BASE = safe_url_base(storage.load_global_config().get("url_base"))
app.state.url_base = URL_BASE
if _STATIC_DIR.is_dir():
    install_spa(app, _STATIC_DIR, URL_BASE)

_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",      # a JSON or text answer is never run as a script
    "X-Frame-Options": "DENY",                # no other site may show Omnisub in a frame (clickjacking)
    "Referrer-Policy": "same-origin",         # links to other sites do not carry Omnisub's address
}


@app.middleware("http")
async def security_headers_and_head(request: Request, call_next):
    """Security headers on every answer (the page itself also gets a Content-Security-Policy, utils/spa.py), and
    HEAD answered like GET without a body: uptime monitors use it."""
    head = request.method == "HEAD"
    if head:
        request.scope["method"] = "GET"
    response = await call_next(request)
    for name, value in _SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    if head:
        async for _ in response.body_iterator:   # drain: the GET's body is not sent
            pass
        from starlette.responses import Response
        headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
        return Response(status_code=response.status_code, headers=headers)
    return response


# Added last = outermost: the prefix is gone before the API-key gate and the routers see the path.
app.add_middleware(UrlBaseMiddleware, url_base=URL_BASE)


if __name__ == "__main__":
    import uvicorn
    
    # Sync rate limiter with config on startup
    conf = storage.load_global_config()
    per_model_rate_limiter.load_config_and_state()
    batch_per_model_rate_limiter.load_config_and_state()
    
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT") or 2945))
