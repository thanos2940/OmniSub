"""
Daily Rate Limit Recovery and Probe Coordination for Queue Workers.
"""

import asyncio
import logging

from utils.rate_limiter import per_model_rate_limiter

logger = logging.getLogger(__name__)


async def recover_daily_limits(queue) -> None:
    """Recover daily-exhausted models and unpause eligible items in the translation queue.
    
    1. Actively probe the API for any model whose recheck window is due (lifts the latch
       early if quota came back before the local midnight boundary).
    2. maybe_reset_daily() lifts the latch at the local reset boundary even when no acquire() runs.
    """
    try:
        from utils.daily_limit_probe import recheck_daily_limits
        await asyncio.wait_for(recheck_daily_limits(force=False), timeout=30.0)
    except asyncio.TimeoutError:
        logger.warning("Auto daily-limit recheck timed out; will retry next loop.")
    except Exception as probe_err:
        logger.warning(f"Auto daily-limit recheck failed: {probe_err}")

    def _is_exhausted(m: str) -> bool:
        return per_model_rate_limiter.get_limiter(m).maybe_reset_daily()

    await asyncio.to_thread(queue.unpause_daily_limit_items, _is_exhausted)
    await asyncio.to_thread(hand_paused_to_runner, queue)


def hand_paused_to_runner(queue) -> int:
    """Episodes waiting for the Gemini API's daily limit go to the agent CLI when it may take whole episodes and can
    translate now (services/engine_policy.py), instead of waiting for the reset. Returns how many."""
    try:
        from services import agent_runner, engine_policy
        if engine_policy.handover_target("model") != "agent":
            return 0
        with queue._conn() as conn:
            ids = [r["id"] for r in conn.execute(
                "SELECT id FROM translation_queue WHERE status = 'paused_daily_limit' AND kind = 'translation'").fetchall()]
        moved = sum(1 for item_id in ids
                    if queue.hand_over(item_id, "agent", "The Gemini API's daily limit is used up; the agent CLI takes it."))
        if moved:
            logger.info(f"{moved} episode(s) waiting for the Gemini API's daily limit handed to the agent runner.")
            agent_runner.nudge()
        return moved
    except Exception as exc:
        logger.warning(f"Could not hand the paused episodes to the agent runner: {exc}")
        return 0
