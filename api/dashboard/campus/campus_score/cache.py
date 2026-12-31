"""Cache keys of the Campus Score leaderboard. One board per period: overall, a
year, or a month (IST). Each key carries the period's version. Approve and revoke
change the version of the periods their points belong to, so a rebuild that read
the old points writes to a key nobody reads any more."""
import logging
import uuid

import pytz
from django.core.cache import cache
from django.db import transaction

from utils.utils import DateTimeUtils

logger = logging.getLogger(__name__)

CAMPUS_LEADERBOARD_KEY = "leaderboard:campus_score"
FIRST_MONTH_KEY = f"{CAMPUS_LEADERBOARD_KEY}:first_month"


def _period_key(year=None, month=None):
    if year is None:
        return f"{CAMPUS_LEADERBOARD_KEY}:all"
    if month is None:
        return f"{CAMPUS_LEADERBOARD_KEY}:{year}"
    return f"{CAMPUS_LEADERBOARD_KEY}:{year}-{month:02}"


def leaderboard_key(year=None, month=None):
    """The current cache key of a period's board. Read it before querying the
    board's data."""
    period = _period_key(year, month)
    try:
        version = cache.get(f"{period}:version")
    except Exception:
        # Not v0: that board may have been dropped since. A one-time key makes
        # this request rebuild instead of serving it.
        logger.warning("Could not read the version of %s", period, exc_info=True)
        return f"{period}:unversioned:{uuid.uuid4().hex}"
    return f"{period}:v{version or 0}"


def _expire_boards(*periods):
    # A random version, so an evicted version key can't bring an old board back.
    # No timeout: the version must outlive every board written under it.
    try:
        cache.set_many({f"{period}:version": uuid.uuid4().hex for period in periods}, timeout=None)
    except Exception:
        logger.warning("Could not clear %s", periods, exc_info=True)


def clear_leaderboard_cache(year, month):
    """Drop every board that includes this month."""
    _expire_boards(_period_key(), _period_key(year), _period_key(year, month))


def clear_overall_leaderboard_cache():
    _expire_boards(_period_key())


def clear_leaderboard_cache_on_commit(awarded_at=None):
    """`awarded_at` is when the points were awarded: a revoke changes the month
    of the original award, not the month of the revoke."""
    if awarded_at:
        day = awarded_at.astimezone(pytz.timezone("Asia/Kolkata"))
    else:
        day = DateTimeUtils.get_ist_today()
    transaction.on_commit(lambda: clear_leaderboard_cache(day.year, day.month))
