from celery import shared_task
from django.core.cache import cache

from api.leaderboard.campus_score_board import (
    current_month, previous_month, rebuild_month, refresh_cached_student_karma,
)
from utils.utils import DateTimeUtils

# One run at a time; the timeout sits below the 15 minute schedule so a crashed
# worker can't hold the lock for good (same as org_aggregates_cron).
LOCK_KEY = "campus_monthly_karma_cron_lock"
LOCK_TIMEOUT = 60 * 14

# The previous month is recalculated on these first days of a month, so karma
# approved late still counts. After that the month is left as it is.
LATE_APPROVAL_DAYS = 7


@shared_task
def refresh_campus_monthly_karma():
    """Recalculate campus_monthly_karma for the current IST month and
    organization.cached_student_karma for the overall board. Returns the number
    of monthly rows written, or -1 if a run was already in progress."""
    if not cache.add(LOCK_KEY, "1", LOCK_TIMEOUT):
        return -1

    try:
        refresh_cached_student_karma()
        months = [current_month()]
        if DateTimeUtils.get_ist_today().day <= LATE_APPROVAL_DAYS:
            months.append(previous_month(*months[0]))
        return sum(rebuild_month(*month) for month in months)
    finally:
        cache.delete(LOCK_KEY)
