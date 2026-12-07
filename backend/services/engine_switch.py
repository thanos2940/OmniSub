"""Bringing the runner and the queue in line when who translates changes (``translation_engine`` or
``second_engine``, see services/engine_policy.py).

* The agent CLI no longer translates episodes (the Gemini API is first and the second engine only takes refused
  lines, or is off): the runner takes no new episode, finishes the ones it has and stops; the episodes waiting for it
  go to the worker.
* The agent CLI translates episodes again (first, or second in standby/both): the runner starts watching the queue,
  when "Start with Omnisub" is on.

The worker reads the settings at every claim, so it needs only a nudge.
"""

import logging
from typing import Dict

from services import engine_policy

logger = logging.getLogger("omnisub.engine_switch")


def apply(before: Dict, after: Dict) -> Dict:
    """``before`` / ``after``: the settings (at least ``translation_engine`` and ``second_engine``) before and after a
    save. Returns what was done."""
    from services import agent_runner
    from utils.translation_queue import TranslationQueue

    was, now = engine_policy.runner_needed(before), engine_policy.runner_needed(after)
    out: Dict = {"first": engine_policy.first(after), "second_engine": engine_policy.second_mode(after)}
    if was and not now:
        runner = agent_runner.get_runner()
        stopping = runner.running()
        if stopping:
            runner.stop(reason="The Gemini API translates the queue now: finishing the episodes in hand, then stopping.")
        moved = TranslationQueue().release_agent_items()
        logger.info(f"Agent runner {'stopping' if stopping else 'not running'}; {moved} waiting episode(s) handed "
                    f"to the Gemini worker. {engine_policy.describe(after)}")
        out.update(runner_stopping=stopping, handed_to_worker=moved)
    elif now and not was:
        started = agent_runner.autostart()
        logger.info(f"Agent runner {'started' if started else 'not started'}. {engine_policy.describe(after)}")
        out["runner_started"] = started
    else:
        agent_runner.nudge()
        logger.info(engine_policy.describe(after))
    try:
        from services.background_worker import worker
        worker.trigger()
    except Exception:
        pass
    return out
