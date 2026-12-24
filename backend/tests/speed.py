"""Limits for tests that measure time (marked ``timing``; see conftest.py)."""
import os

# Windows wakes sleeping threads on a ~15.6 ms timer tick, so a heartbeat that sleeps 10 ms can come up to two
# ticks late with nothing blocking the event loop.
TIMER_SLACK_MS = 32.0 if os.name == "nt" else 0.0


def stall_limit_ms(limit_ms: float) -> float:
    """How late a heartbeat may be on this platform before it counts as a stalled event loop."""
    return limit_ms + TIMER_SLACK_MS
