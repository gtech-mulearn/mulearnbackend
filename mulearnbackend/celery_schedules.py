"""The beat schedules, and which of them a deployment registers (the BEAT_SCHEDULES setting).

A stopgap until schedules are enabled one at a time behind flags (ADR-042). This is
deployment configuration, not a feature switch.

SCHEDULES lives here, not in settings.py, so mulearnbackend/config_settings.py can check
BEAT_SCHEDULES's names (validate) when typed configuration is validated, at startup and by
config_check, before settings.py has run. This module imports nothing from the settings.
"""
from celery.schedules import crontab
from django.core.exceptions import ImproperlyConfigured

KEYWORDS = ("all", "none")

# Every beat schedule. settings.py registers the ones BEAT_SCHEDULES chooses as CELERY_BEAT_SCHEDULE.
SCHEDULES = {
    'intern-daily-status-cron': {
        'task': 'mu_celery.intern_cron.intern_daily_status_cron',
        'schedule': crontab(hour=0, minute=5),
    },
    # 18:30 UTC = 00:00 IST: ends tenures whose end_date passed the IST day before.
    'intern-tenure-end-cron': {
        'task': 'mu_celery.intern_cron.intern_tenure_end_cron',
        'schedule': crontab(hour=18, minute=30),
    },
    'intern-task-deadline-cron': {
        'task': 'mu_celery.intern_cron.intern_task_deadline_cron',
        'schedule': crontab(hour=0, minute=10),
    },
    # 18:35 UTC = 00:05 IST the next day, so it fires at the start of the IST
    # day the monthly review window opens / closes.
    'intern-monthly-review-window-cron': {
        'task': 'mu_celery.intern_cron.intern_monthly_review_window_cron',
        'schedule': crontab(hour=18, minute=35),
    },
    'update-alumni-status-cron': {
        'task': 'mu_celery.alumni_cron.update_alumni_status_cron',
        'schedule': crontab(hour=0, minute=15),
    },
    'transition-mentorship-session-statuses': {
        'task': 'mu_celery.mentor_tasks.transition_mentorship_session_statuses',
        'schedule': crontab(minute='*/15'),
    },
    'expire-stale-mentor-applications': {
        'task': 'mu_celery.mentor_tasks.expire_stale_applications',
        'schedule': crontab(hour=0, minute=20),
    },
    'expire-stale-mentor-grants': {
        'task': 'mu_celery.mentor_tasks.expire_stale_grants',
        'schedule': crontab(hour=0, minute=25),
    },
    'expire-stale-company-jobs': {
        'task': 'mu_celery.company_tasks.expire_stale_jobs',
        'schedule': crontab(hour=0, minute=30),
    },
    'transition-event-statuses': {
        'task': 'mu_celery.event_cron.transition_event_statuses_task',
        'schedule': crontab(hour=0, minute=35),
    },
    # Keeps organization.cached_total_karma / .cached_member_count fresh for the
    # campus search sort. Every 15 minutes: these drive ranking, not correctness,
    # so some lag is acceptable, but a daily refresh would visibly stale the
    # leaderboard.
    'refresh-org-aggregates-cron': {
        'task': 'mu_celery.org_aggregates_cron.refresh_org_aggregates',
        'schedule': crontab(minute='*/15'),
    },
    # Keeps learning_circle.cached_total_karma / .cached_rank fresh for the
    # circle detail view's ranking display. Same 15-minute cadence and lag
    # rationale as refresh-org-aggregates-cron above.
    'refresh-learning-circle-aggregates-cron': {
        'task': 'mu_celery.learning_circle_aggregates_cron.refresh_learning_circle_aggregates',
        'schedule': crontab(minute='*/15'),
    },
    'refresh-leaderboards-cron': {
        'task': 'mu_celery.leaderboard_cron.refresh_leaderboards',
        'schedule': crontab(hour='0,12', minute=0),  # 00:00 and 12:00 UTC
    },
    # Push notifications (docs/push-notifications.md).
    'push-engagement-hourly': {
        'task': 'mu_celery.push_tasks.run_engagement',
        'schedule': crontab(minute=5),
    },
    'push-dispatch-due-campaigns': {
        'task': 'mu_celery.push_tasks.dispatch_due_campaigns',
        'schedule': crontab(minute='*'),
    },
    'push-purge-logs-daily': {
        'task': 'mu_celery.push_tasks.purge_push_logs',
        'schedule': crontab(hour=1, minute=40),
    },
    # Expire unfinished uploads and delete unused images (via the media worker).
    'media-cleanup': {
        'task': 'mu_celery.media_cleanup.media_cleanup',
        'schedule': crontab(minute='*/30'),
    },
    # 21:15 UTC = 02:45 IST: delete published outbox rows and inbox rows older than 30 days
    # (issue 0063). It starts no batch after 20 minutes, so it is done before the reconcile.
    'messaging-purge-daily': {
        'task': 'building_blocks.messaging.purge_daily',
        'schedule': crontab(hour=21, minute=15),
    },
    # 21:45 UTC = 03:15 IST: every wallet against its ledger sum (issue 0100). Read-only.
    'contributions-reconcile-nightly': {
        'task': 'contributions.reconcile_nightly',
        'schedule': crontab(hour=21, minute=45),
    },
    # Temporary: checks that celery beat runs. Count goes up by 1 every minute.
    # See mu_celery/beat_test_cron.py. Remove once beat is confirmed. A crontab, not
    # 60.0: an interval has no slot every beat agrees on (building_blocks/scheduling.py).
    'beat-test-counter': {
        'task': 'mu_celery.beat_test_cron.beat_test_counter',
        'schedule': crontab(minute='*'),
    },
}


def parse_selection(selection: str) -> list[str]:
    """The comma-separated items of ``selection``, in order.

    Spaces around items, empty items (a trailing comma) and repeats are dropped. Keywords are
    case-insensitive, so they come back in lower case; schedule names keep their case.
    """
    items = (item.strip() for item in (selection or "").split(","))
    return list(dict.fromkeys(item.lower() if item.lower() in KEYWORDS else item for item in items if item))


def _conflict(names: list[str]) -> str | None:
    """The error for a keyword combined with anything else, or None."""
    keywords = [name for name in names if name in KEYWORDS]
    if not keywords or len(names) == 1:
        return None
    if len(keywords) > 1:
        return f"BEAT_SCHEDULES: {' and '.join(keywords)} can't be used together; use one of them on its own."
    others = [name for name in names if name not in KEYWORDS]
    return f"BEAT_SCHEDULES: {keywords[0]} must be used on its own, not with {', '.join(others)}."


def select_schedules(schedule: dict, selection: str) -> dict:
    """Return a new dict with the entries of ``schedule`` that ``selection`` chooses.

    ``selection`` is ``all`` (also when unset, empty or only commas), ``none``, or a
    comma-separated list of schedule names (parse_selection). Keywords are case-insensitive
    and valid only on their own. Unknown names raise ImproperlyConfigured.
    """
    names = parse_selection(selection)
    conflict = _conflict(names)
    if conflict:
        raise ImproperlyConfigured(conflict)
    if not names or names == ["all"]:
        return dict(schedule)
    if names == ["none"]:
        return {}
    unknown = [n for n in names if n not in schedule]
    if unknown:
        raise ImproperlyConfigured(
            f"BEAT_SCHEDULES names unknown schedules: {', '.join(unknown)}. "
            f"Known schedules: {', '.join(sorted(schedule))}."
        )
    return {n: schedule[n] for n in names}


def validate(selection: str) -> str | None:
    """The error select_schedules(SCHEDULES, selection) would raise, or None (typed configuration's check)."""
    try:
        select_schedules(SCHEDULES, selection)
    except ImproperlyConfigured as error:
        return str(error)
    return None
