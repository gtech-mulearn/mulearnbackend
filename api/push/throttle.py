"""
Global push send budget, shared by every Celery worker through the state
Redis alias (building_blocks/cache.py; an evicted counter would refill the budget): a fixed one-minute window counter. A chunk that would overrun the
budget is not sent; its task reschedules itself for the next window, so a big
campaign spreads out instead of hammering FCM, Redis and the database.
"""
import time

from building_blocks.cache import state


def _window_key(now: float) -> str:
    return f"push:rate:{int(now // 60)}"


def reserve(count: int, per_minute: int, now: float = None) -> int:
    """Try to reserve `count` sends in the current minute.
    Returns 0 when reserved, else the seconds to wait before retrying."""
    if count <= 0:
        return 0
    now = time.time() if now is None else now
    key = _window_key(now)
    try:
        state.add(key, 0, timeout=120)
        used = state.incr(key, count)
    except Exception:
        # Redis down: send anyway rather than stall every push; FCM's own
        # quota still protects the provider.
        return 0
    if used > per_minute:
        try:
            state.decr(key, count)
        except Exception:
            pass
        return max(1, 60 - int(now % 60))
    return 0
