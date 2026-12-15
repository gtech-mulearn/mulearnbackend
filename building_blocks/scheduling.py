"""Each scheduled slot runs once, and every run is recorded (issue 0067, ADR-042).

There should be exactly one beat, but two can run at once: after a failover, or when a beat is
restarted mid-slot. So every beat entry's task is wrapped in scheduled(name), name being its
SCHEDULES key (mulearnbackend/celery_schedules.py):

    @shared_task
    @scheduled("refresh-leaderboards-cron")
    def refresh_leaderboards():
        ...

Before the body runs, the run claims (name, slot_start) in schedule_run. The primary key makes the
claim atomic: a second run of the same slot finds the row and returns None without running the
body. The run then records succeeded or failed, with finished_at.

The slot is the time the beat scheduled the run, not when a worker got to it, so a run that waited
in the queue still dedupes. SlotScheduler, the beat's scheduler (CELERY_BEAT_SCHEDULER), stamps it
on every message as the mu_slot_start header: the latest time, at or before the beat sends the
message, that the entry's crontab matches, in UTC, to the minute. On time, that is the time the
entry was due; for a beat catching up on slots it missed (restarted with an old schedule file, or a
standby taking over) it is the latest of them, the one a beat that missed nothing is running. It
depends on the clock alone, not on what a beat ran last, so every beat names a slot the same way.
That is why every beat entry must be a crontab (tests/architecture/test_scheduled_tasks.py): an
interval schedule counts from each beat's own start, so two beats' slots would differ.

Who may run a claimed slot:
- The run that claimed it. Its claimed_by is the Celery task id, which a retry and a redelivery
  keep. So a retry of a failed run, or a message redelivered after a worker died (acks_late), takes
  the row over and runs again. Once the slot has succeeded, nothing runs it again.
- No other run: another beat's message for the same slot has another task id, so it is skipped.

The takeover can't tell a dead worker from a live one: it takes over a row that is still running.
So a message redelivered while its first run is still going (an acks_late run that outlasts the
broker's visibility timeout, or one restored when the worker lost its broker connection) runs the
body a second time, alongside the first. Refusing running rows instead would lose the slot when a
killed worker process's message is requeued at once (reject_on_worker_lost). Only
mu_task(idempotent=True) makes a task acks_late, so a scheduled task declared that way must also be
safe to run twice at once. Every @scheduled task today is a plain shared_task, acknowledged on
receipt and never redelivered.

A run without the header (a .delay() by hand, or a beat that isn't using SlotScheduler) claims the
minute it started in, and logs a warning. Calling the function directly, outside a Celery run
(a test, a management command), claims nothing and runs the body.

A claim must commit at once, or another worker can't see it: a run inside a transaction raises
ScheduledRunInTransaction. Celery runs tasks outside any transaction.

The rows are also the heartbeat: heartbeats() reports each entry's seconds since its last success
and whether it is late, and manage.py schedule_heartbeats prints them.
"""

import copy
import functools
import logging
from datetime import datetime, timedelta, timezone

from celery import current_task
from celery.beat import PersistentScheduler
from celery.schedules import crontab
from django.db import IntegrityError, transaction

from building_blocks import clock

logger = logging.getLogger(__name__)

SLOT_HEADER = "mu_slot_start"


class ScheduledRunInTransaction(RuntimeError):
    """A scheduled run started inside a transaction, so other workers couldn't see its claim."""


def floor_minute(moment: datetime) -> datetime:
    """moment in UTC, without seconds."""
    return moment.astimezone(timezone.utc).replace(second=0, microsecond=0)


# How far back latest_crontab_time looks. Every crontab the beat runs matches more often than this
# (a leap day matches once in four years); one that doesn't gets no slot, and its run claims the
# minute it starts in.
LOOKBACK = timedelta(days=4 * 366)


def latest_crontab_time(schedule: crontab, now: datetime) -> datetime | None:
    """The latest minute at or before now that schedule matches, in the schedule's time zone.

    It matches as Celery does: the minute, hour, day of month, month and day of week all match,
    the day of week counted from Sunday as 0. A day, then an hour, that doesn't match is skipped
    whole, so even a yearly crontab takes a few hundred steps.
    """
    moment = now.astimezone(schedule.tz).replace(second=0, microsecond=0)
    oldest = moment - LOOKBACK
    while moment >= oldest:
        if (
            moment.month not in schedule.month_of_year
            or moment.day not in schedule.day_of_month
            or moment.isoweekday() % 7 not in schedule.day_of_week
        ):
            moment = moment.replace(hour=23, minute=59) - timedelta(days=1)
        elif moment.hour not in schedule.hour:
            moment = moment.replace(minute=59) - timedelta(hours=1)
        elif moment.minute not in schedule.minute:
            moment -= timedelta(minutes=1)
        else:
            return moment
    return None


def slot_of(entry) -> datetime | None:
    """The slot a beat entry is being sent for, in UTC and to the minute; None if it isn't a crontab.

    The latest time the crontab matches at or before the schedule's clock reads now, which for an
    entry the beat sends on time is the time it was due.
    """
    schedule = entry.schedule
    if not isinstance(schedule, crontab):
        return None
    latest = latest_crontab_time(schedule, schedule.maybe_make_aware(schedule.now()))
    return floor_minute(latest) if latest is not None else None


class SlotScheduler(PersistentScheduler):
    """The beat's scheduler: stamps each message with its slot (SLOT_HEADER)."""

    def apply_async(self, entry, producer=None, advance=True, **kwargs):
        slot = slot_of(entry)
        if advance:
            entry = self.reserve(entry)
        if slot is not None:
            # A copy, so the header never reaches the stored schedule.
            entry = copy.copy(entry)
            headers = {**(entry.options.get("headers") or {}), SLOT_HEADER: slot.isoformat()}
            entry.options = {**entry.options, "headers": headers}
        return super().apply_async(entry, producer=producer, advance=False, **kwargs)


def _stamped_slot(request) -> str | None:
    """The slot SlotScheduler stamped. Celery puts a custom header on the request and in its headers."""
    stamped = getattr(request, SLOT_HEADER, None)
    if stamped:
        return stamped
    return (getattr(request, "headers", None) or {}).get(SLOT_HEADER)


def _slot(name: str, request) -> datetime:
    stamped = _stamped_slot(request)
    if stamped:
        return floor_minute(datetime.fromisoformat(stamped))
    logger.warning("%s: no %s header, so the slot is the minute the run started", name, SLOT_HEADER)
    return floor_minute(clock.now())


def _claim(name: str, slot: datetime, task_id: str) -> bool:
    """Claim the slot for this task id; False if another run has it or it already succeeded."""
    from building_blocks.models import ScheduleRun

    now = clock.now()
    try:
        ScheduleRun.objects.create(
            schedule=name, slot_start=slot, claimed_by=task_id, claimed_at=now, status=ScheduleRun.Status.RUNNING
        )
        return True
    except IntegrityError:
        # The slot has a row. Take it over only if this task id claimed it and it hasn't succeeded.
        taken = (
            ScheduleRun.objects.filter(schedule=name, slot_start=slot, claimed_by=task_id)
            .exclude(status=ScheduleRun.Status.SUCCEEDED)
            .update(status=ScheduleRun.Status.RUNNING, claimed_at=now, finished_at=None)
        )
        return taken == 1


def _finish(name: str, slot: datetime, task_id: str, succeeded: bool) -> None:
    from building_blocks.models import ScheduleRun

    status = ScheduleRun.Status.SUCCEEDED if succeeded else ScheduleRun.Status.FAILED
    try:
        ScheduleRun.objects.filter(schedule=name, slot_start=slot, claimed_by=task_id).update(
            status=status, finished_at=clock.now()
        )
    except Exception:
        # The body has run, so its outcome stands. The row stays running, and the missing success
        # shows in seconds_since_last_success.
        logger.exception("%s: couldn't record the %s run for slot %s", name, status, slot.isoformat())


def scheduled(name: str):
    """Run the task body at most once per slot of the beat entry name, and record each run."""

    def decorate(func):
        @functools.wraps(func)
        def run(*args, **kwargs):
            request = current_task.request if current_task else None
            task_id = getattr(request, "id", None)
            if not task_id:
                return func(*args, **kwargs)
            if transaction.get_connection().in_atomic_block:
                raise ScheduledRunInTransaction(
                    f"{name}: a scheduled run must start outside a transaction, so its claim commits at once."
                )
            slot = _slot(name, request)
            if not _claim(name, slot, task_id):
                logger.info("%s: slot %s already claimed, skipping", name, slot.isoformat())
                return None
            try:
                result = func(*args, **kwargs)
            except Exception:
                _finish(name, slot, task_id, succeeded=False)
                raise
            _finish(name, slot, task_id, succeeded=True)
            return result

        run.schedule_name = name
        return run

    return decorate


def seconds_since_last_success(name: str, now: datetime | None = None) -> float | None:
    """Seconds since the schedule's last successful run finished; None if it never succeeded.

    The heartbeat behind the missed-schedule alert (docs/architecture/05-events-and-background-work.md).
    The query walks idx_schedule_run_schedule_finished backwards to the newest success.
    """
    from building_blocks.models import ScheduleRun

    last = (
        ScheduleRun.objects.filter(schedule=name, status=ScheduleRun.Status.SUCCEEDED, finished_at__isnull=False)
        .order_by("-finished_at")
        .values_list("finished_at", flat=True)
        .first()
    )
    if last is None:
        return None
    return max(((now or clock.now()) - last) / timedelta(seconds=1), 0.0)


def interval_of(schedule, now: datetime) -> float | None:
    """Seconds between a crontab's last two times at or before now; None if it isn't a crontab."""
    if not isinstance(schedule, crontab):
        return None
    latest = latest_crontab_time(schedule, now)
    previous = latest_crontab_time(schedule, latest - timedelta(minutes=1)) if latest is not None else None
    if previous is None:
        return None
    return (latest - previous) / timedelta(seconds=1)


def heartbeats(entries: dict, now: datetime | None = None) -> list[dict]:
    """Every beat entry's heartbeat, by name: the seconds since its last success, its interval, and
    whether it is late, more than two intervals without a success (the scheduled-run SLO in
    docs/architecture/11-reliability-and-observability.md).

    entries has CELERY_BEAT_SCHEDULE's shape. An entry with no success yet isn't late: a new
    deployment has none, and the rows can't tell it from a schedule that never worked.
    """
    now = now or clock.now()
    found = []
    for name, entry in sorted(entries.items()):
        since = seconds_since_last_success(name, now)
        interval = interval_of(entry["schedule"], now)
        late = since is not None and interval is not None and since > 2 * interval
        found.append({"schedule": name, "seconds_since_success": since, "interval_seconds": interval, "late": late})
    return found
