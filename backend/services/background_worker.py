"""
Background Worker Service (Modular Facade).

Drives the background queue loop, off-peak scheduling, embedded extraction,
and translation job execution. Decomposed into single-responsibility submodules
under ``services.worker``.
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Dict, List, Optional

from utils.translation_queue import TranslationQueue
from utils import storage
from services import work_hold
from services.worker.scheduler import get_schedule_ceiling
from services.worker.daily_probe import recover_daily_limits
from services.worker.extraction_worker import dispatch_extractions
from services.worker.translation_item_worker import process_translation_item, _record_target

logger = logging.getLogger(__name__)


class BackgroundTranslationWorker:
    def __init__(self):
        self.queue = TranslationQueue()
        self.running_task: Optional[asyncio.Task] = None
        self._shutdown_event = asyncio.Event()
        self._new_item_event = asyncio.Event()
        self.active_tasks: dict = {}  # Dict[str, asyncio.Task] mapping item_id -> running Task
        self._extraction_tasks: set = set()   # the loop's extraction and export-retry tasks (see work_in_hand)
        self._export_tasks: set = set()
        self._last_task_sync_at = 0.0
        self._loop: Optional[asyncio.AbstractEventLoop] = None   # the loop the worker runs on (set by start)

    def cancel_task(self, item_id: str) -> bool:
        """Cancel an in-flight translation task by queue item_id (callable from any thread)."""
        task = self.active_tasks.get(item_id)
        if task and not task.done():
            loop = task.get_loop()
            try:
                here = asyncio.get_running_loop()
            except RuntimeError:
                here = None
            if here is loop or not loop.is_running():
                task.cancel()
            else:   # a request handler's thread or the autopilot's: Task.cancel is not thread-safe
                loop.call_soon_threadsafe(task.cancel)
            return True
        return False

    def work_in_hand(self) -> Dict[str, List[str]]:
        """What this worker runs right now, as the job ids it reports under (``bg_<item>`` for a translation,
        ``extract_<item>`` for an extraction) plus export retries, which have no job. Read from the loop's own
        task sets, so a task counts from the moment it is created, before its job is registered."""
        def live(tasks) -> list:
            try:
                return [t for t in list(tasks) if not t.done()]
            except RuntimeError:   # changed size while copied (read from another thread): look again next time
                return []
        translations = [f"bg_{item_id}" for item_id, t in list(self.active_tasks.items()) if not t.done()]
        extractions = [t.get_name() for t in live(self._extraction_tasks)]
        exports = [t.get_name() for t in live(self._export_tasks)]
        return {"translations": translations, "extractions": extractions, "exports": exports}

    @property
    def stopping(self) -> bool:
        """The server is shutting down: a translation cut off now is resumed at the next start, not cancelled."""
        return self._shutdown_event.is_set()

    def cancel_all_tasks(self) -> int:
        """Cancel all in-flight translation tasks (callable from any thread)."""
        cancelled = sum(1 for item_id in list(self.active_tasks) if self.cancel_task(item_id))
        self.active_tasks.clear()
        self.trigger()
        return cancelled

    def _claim_translation(self, cfg: Dict, max_priority: Optional[int]) -> Optional[Dict]:
        """The next episode for the Gemini API (services/engine_policy.py). While the API takes the queue: any waiting
        episode, except those handed to a runner that can translate them; none while the API cannot translate (no
        key, daily limit used up) and the runner can take over. Otherwise only the episodes handed to the API."""
        from services import engine_policy
        if not engine_policy.takes_queue("model", cfg):
            return self.queue.claim_next(max_priority=max_priority, model_only=True)
        runner_works = engine_policy.runner_needed(cfg) and engine_policy.agent_available()
        if runner_works and not engine_policy.model_available(cfg):
            return None
        return self.queue.claim_next(max_priority=max_priority, exclude_agent=runner_works)

    def start(self):
        if not self.running_task or self.running_task.done():
            self._loop = asyncio.get_running_loop()
            self._shutdown_event.clear()
            self._new_item_event.clear()
            self.running_task = asyncio.create_task(self._run_loop())
            logger.info("BackgroundTranslationWorker started.")

    def stop(self):
        self._shutdown_event.set()
        self._new_item_event.set()
        for task in list(self.active_tasks.values()):
            if not task.done():
                task.cancel()
        for task in list(self._extraction_tasks) + list(self._export_tasks):
            if not task.done():
                task.cancel()
        if self.running_task and not self.running_task.done():
            self.running_task.cancel()
        logger.info("BackgroundTranslationWorker stopped.")

    async def stop_async(self, timeout: float = 5.0) -> bool:
        """Signal shutdown, cancel all worker/child tasks, and await completion up to ``timeout``.

        Returns True when all worker tasks exited cleanly within ``timeout``, False if any
        task remained pending past the deadline. Any interrupted model-worker items still in
        ``running`` after the wait are requeued atomically in SQL (leaving agent claims alone).
        """
        self._shutdown_event.set()
        self._new_item_event.set()

        interrupted_item_ids = list(self.active_tasks.keys())
        tasks_to_wait = set()
        if self.running_task and not self.running_task.done():
            tasks_to_wait.add(self.running_task)
        for task in list(self.active_tasks.values()):
            if not task.done():
                tasks_to_wait.add(task)
        for task in list(self._extraction_tasks) + list(self._export_tasks):
            if not task.done():
                tasks_to_wait.add(task)

        for task in tasks_to_wait:
            task.cancel()

        all_stopped = True
        if tasks_to_wait:
            done, pending = await asyncio.wait(tasks_to_wait, timeout=max(0.0, float(timeout)))
            for task in done:
                if not task.cancelled():
                    try:
                        task.exception()
                    except Exception:
                        pass
            if pending:
                all_stopped = False
                logger.warning(
                    f"BackgroundTranslationWorker shutdown timed out after {timeout:.1f}s "
                    f"with {len(pending)} task(s) still running."
                )

        self.active_tasks.clear()

        if interrupted_item_ids:
            requeue_fn = getattr(self.queue, "requeue_interrupted_running", None)
            if callable(requeue_fn):
                try:
                    await asyncio.to_thread(requeue_fn, interrupted_item_ids)
                except Exception as exc:
                    logger.warning(f"Failed to requeue interrupted model-worker items on shutdown: {exc}")

        logger.info("BackgroundTranslationWorker stopped.")
        return all_stopped

    def trigger(self):
        """Wake up the worker loop immediately to process a new task (callable from any thread: enqueues
        happen in request threads and the runner's lanes; asyncio.Event.set is not thread-safe)."""
        loop = self._loop
        try:
            here = asyncio.get_running_loop()
        except RuntimeError:
            here = None
        if loop is None or not loop.is_running() or here is loop:
            self._new_item_event.set()
        else:
            loop.call_soon_threadsafe(self._new_item_event.set)

    def _schedule_ceiling(self, config: dict) -> Optional[int]:
        """Off-peak scheduling: max claimable priority right now, or None for unrestricted."""
        return get_schedule_ceiling(config)

    async def _dispatch_extractions(self, extraction_tasks: set, global_config: dict,
                                    max_priority: Optional[int]) -> None:
        """Fill the embedded-extraction lane up to its own concurrency cap."""
        await dispatch_extractions(self.queue, extraction_tasks, global_config, max_priority, self.trigger)

    def _next_retry_timeout(self) -> float:
        """Compute idle wait timeout from the earliest pending retry timestamp."""
        timeout_val = 15.0
        try:
            with self.queue._conn() as conn:
                cursor = conn.execute(
                    "SELECT MIN(next_retry_at) as earliest FROM translation_queue WHERE status = 'pending' AND next_retry_at IS NOT NULL"
                )
                r = cursor.fetchone()
                if r and r["earliest"]:
                    earliest_dt = datetime.fromisoformat(r["earliest"])
                    delay = (earliest_dt - datetime.now(timezone.utc)).total_seconds()
                    if 0 < delay < 60.0:
                        timeout_val = max(1.0, delay)
                    elif delay >= 60.0:
                        timeout_val = 60.0
        except Exception:
            pass
        return timeout_val

    async def _process_item(self, item: dict, global_config: dict):
        """Process one translation queue item."""
        await process_translation_item(self.queue, item, global_config)

    async def _run_loop(self):
        active_tasks = set()
        extraction_tasks = self._extraction_tasks = set()
        export_tasks = self._export_tasks = set()
        while not self._shutdown_event.is_set():
            try:
                global_config = storage.load_global_config()

                # Adaptive concurrency: effective parallel-episode count.
                from utils.concurrency_controller import concurrency_manager
                from utils.model_resolver import resolve_model
                concurrency_manager.set_defaults(
                    enabled=global_config.get("adaptive_concurrency_enabled", False),
                    base=global_config.get("concurrent_episodes", 2),
                    c_max=global_config.get("concurrency_max", 6),
                )
                model_name = resolve_model("translation")
                concurrent_episodes = concurrency_manager.current(model_name)

                # 1. Recover daily-exhausted models and unpause queue items
                await recover_daily_limits(self.queue)

                # Off-peak scheduling ceiling
                max_priority = self._schedule_ceiling(global_config)

                # While an update waits for the work in hand (services/work_hold.py) no lane starts anything.
                # Re-checked right before each lane dispatch and before the pause branch so a hold taken
                # while an await is in flight is never slipped past.

                # Embedded-subtitle extraction lane (runs even when translation worker is paused)
                if not work_hold.reason():
                    await self._dispatch_extractions(extraction_tasks, global_config, max_priority)

                # Export retry lane (Requirement R1 - runs even when translation worker is paused)
                if not work_hold.reason():
                    from services.worker.export_retry_worker import dispatch_export_retries
                    await dispatch_export_retries(self.queue, export_tasks, global_config, self.trigger)

                # Release abandoned agent claims once a minute.
                import time as _time
                _now_mono = _time.monotonic()
                if _now_mono - self._last_task_sync_at >= 60.0:
                    self._last_task_sync_at = _now_mono
                    try:
                        from services.agent_task_service import agent_task_service
                        await asyncio.to_thread(agent_task_service.housekeeping)
                    except Exception:
                        pass

                # Check global pause switch (pauses only translation claiming), and the update hold
                if work_hold.reason() or global_config.get("queue_worker_paused", False):
                    try:
                        await asyncio.wait_for(self._new_item_event.wait(), timeout=5.0)
                    except asyncio.TimeoutError:
                        pass
                    self._new_item_event.clear()
                    completed = {t for t in active_tasks | extraction_tasks | export_tasks if t.done()}
                    active_tasks.difference_update(completed)
                    extraction_tasks.difference_update(completed)
                    export_tasks.difference_update(completed)
                    continue

                # Translation concurrency gate
                if len(active_tasks) >= concurrent_episodes:
                    done, _ = await asyncio.wait(active_tasks, return_when=asyncio.FIRST_COMPLETED)
                    active_tasks.difference_update(done)
                    continue

                # 2. Get next pending item and claim it atomically: which ones depends on who translates
                # (services/engine_policy.py). The awaits above may have let an update hold in.
                item = None if work_hold.reason() else await asyncio.to_thread(
                    self._claim_translation, global_config, max_priority)
                if not item:
                    timeout_val = await asyncio.to_thread(self._next_retry_timeout)

                    # Whichever comes first: a new item, a running translation finishing, or the timeout (a
                    # gather here waited for a new item AND a finished translation, so a queued episode sat
                    # until the timeout while others were translating).
                    waiter = asyncio.ensure_future(self._new_item_event.wait())
                    try:
                        await asyncio.wait({waiter, *active_tasks}, timeout=timeout_val,
                                           return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        waiter.cancel()

                    self._new_item_event.clear()
                    completed = {t for t in active_tasks if t.done()}
                    active_tasks.difference_update(completed)
                    continue

                logger.info(f"Background worker processing task {item['id']}: {item['project_name']} - {item['episode_name']} (active tasks: {len(active_tasks) + 1})")
                
                task = asyncio.create_task(self._process_item(item, global_config))
                active_tasks.add(task)
                self.active_tasks[item["id"]] = task
                
                def clean_task(t, iid=item["id"]):
                    active_tasks.discard(t)
                    self.active_tasks.pop(iid, None)
                    self.trigger()
                task.add_done_callback(clean_task)

            except asyncio.CancelledError:
                self.active_tasks.clear()
                for t in active_tasks | extraction_tasks | export_tasks:
                    t.cancel()
                if active_tasks or extraction_tasks or export_tasks:
                    await asyncio.gather(*(active_tasks | extraction_tasks | export_tasks), return_exceptions=True)
                break
            except Exception as e:
                logger.error(f"Error in background worker loop: {e}", exc_info=True)
                await asyncio.sleep(30)


# Singleton worker instance
worker = BackgroundTranslationWorker()

__all__ = [
    "BackgroundTranslationWorker",
    "worker",
    "_record_target",
]
