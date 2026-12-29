"""Cache keys of the Campus Score leaderboard. One key per period: overall, a
year, or a month (IST). Approve and revoke clear the keys their points belong to
so the board never shows stale points."""
import logging

import pytz
from django.core.cache import cache
from django.db import transaction

from utils.utils import DateTimeUtils

logger = logging.getLogger(__name__)

CAMPUS_LEADERBOARD_KEY = "leaderboard:campus_score"
FIRST_MONTH_KEY = f"{CAMPUS_LEADERBOARD_KEY}:first_month"


def leaderboard_key(year=None, month=None):
    if year is None:
        return f"{CAMPUS_LEADERBOARD_KEY}:all"
    if month is None:
        return f"{CAMPUS_LEADERBOARD_KEY}:{year}"
    return f"{CAMPUS_LEADERBOARD_KEY}:{year}-{month:02}"


def clear_leaderboard_cache(year, month):
    """Drop every board that includes this month."""
    keys = [leaderboard_key(), leaderboard_key(year), leaderboard_key(year, month)]
    try:
        cache.delete_many(keys)
    except Exception:
        logger.warning("Could not clear %s", keys, exc_info=True)


def clear_leaderboard_cache_on_commit(awarded_at=None):
    """`awarded_at` is when the points were awarded: a revoke changes the month
    of the original award, not the month of the revoke."""
    if awarded_at:
        day = awarded_at.astimezone(pytz.timezone("Asia/Kolkata"))
    else:
        day = DateTimeUtils.get_ist_today()
    transaction.on_commit(lambda: clear_leaderboard_cache(day.year, day.month))
