"""The slot a beat stamps, and what scheduled() does outside a claimed run (issue 0067).

Claims need schedule_run, so they are tested on the MySQL tier (test_scheduling_mysql.py).
"""

import time
from datetime import datetime, timedelta, timezone

import pytest
from celery import Celery
from celery.beat import ScheduleEntry
from celery.schedules import crontab, schedule

from building_blocks import scheduling
from building_blocks.scheduling import (
    SLOT_HEADER,
    SlotScheduler,
    floor_minute,
    interval_of,
    latest_crontab_time,
    scheduled,
    slot_of,
)

UTC = timezone.utc

app = Celery("scheduling-tests", set_as_current=False)
app.conf.enable_utc = True
app.conf.timezone = "UTC"


def entry(run_schedule, last_run_at, now):
    """A beat entry whose schedule reads now as its clock. tests.job isn't a registered task, so
    the scheduler sends it by name (send_task)."""
    run_schedule.nowfun = lambda: now
    run_schedule.app = app
    return ScheduleEntry(name="job", task="tests.job", schedule=run_schedule, last_run_at=last_run_at, app=app)


def test_floor_minute_drops_seconds_and_converts_to_utc():
    ist = timezone(timedelta(hours=5, minutes=30))

    assert floor_minute(datetime(2026, 12, 15, 5, 35, 59, 999999, tzinfo=ist)) == datetime(
        2026, 12, 15, 0, 5, tzinfo=UTC
    )


def test_a_due_crontab_entrys_slot_is_its_crontab_time_not_now():
    due = entry(
        crontab(hour=0, minute=5),
        last_run_at=datetime(2026, 12, 14, 0, 5, 0, 120000, tzinfo=UTC),
        now=datetime(2026, 12, 15, 0, 7, 42, tzinfo=UTC),  # beat got to it late
    )

    assert slot_of(due) == datetime(2026, 12, 15, 0, 5, tzinfo=UTC)


def test_two_beats_with_different_state_agree_on_the_slot():
    # One beat ran the last slot; the other started fresh at 23:00 and has never run it.
    now = datetime(2026, 12, 15, 0, 15, 0, 4000, tzinfo=UTC)
    seasoned = entry(crontab(minute="*/15"), last_run_at=datetime(2026, 12, 15, 0, 0, 0, 9000, tzinfo=UTC), now=now)
    fresh = entry(crontab(minute="*/15"), last_run_at=datetime(2026, 12, 15, 0, 3, 11, tzinfo=UTC), now=now)

    assert slot_of(seasoned) == slot_of(fresh) == datetime(2026, 12, 15, 0, 15, tzinfo=UTC)


def test_a_beat_catching_up_names_the_latest_missed_slot_as_a_beat_on_time_does():
    # One beat ran 00:00; the other restarted with a schedule file from yesterday 23:00, so it
    # missed five slots and runs the job once now. Both must name 00:15, or both would run it.
    now = datetime(2026, 12, 15, 0, 15, 0, 400000, tzinfo=UTC)
    on_time = entry(crontab(minute="*/15"), last_run_at=datetime(2026, 12, 15, 0, 0, 0, 9000, tzinfo=UTC), now=now)
    stale = entry(crontab(minute="*/15"), last_run_at=datetime(2026, 12, 14, 23, 0, 0, 2000, tzinfo=UTC), now=now)

    assert slot_of(on_time) == slot_of(stale) == datetime(2026, 12, 15, 0, 15, tzinfo=UTC)


@pytest.mark.parametrize(
    ("run_schedule", "now", "slot"),
    [
        # Mondays at 03:00, sent on a Tuesday: the Monday before (Celery counts Sunday as day 0).
        (crontab(minute=0, hour=3, day_of_week=1), datetime(2026, 12, 15, 9, 0), datetime(2026, 12, 14, 3, 0)),
        # The 1st of every quarter at 06:30, sent in the middle of December.
        (
            crontab(minute=30, hour=6, day_of_month=1, month_of_year="1,4,7,10"),
            datetime(2026, 12, 15, 9, 0),
            datetime(2026, 10, 1, 6, 30),
        ),
        # Day of month and day of week must both match, as in Celery: the 13th that is a Friday.
        (crontab(minute=0, hour=0, day_of_month=13, day_of_week=5), datetime(2026, 12, 15), datetime(2026, 11, 13)),
        # On the minute itself.
        (crontab(minute="*/5"), datetime(2026, 12, 15, 0, 10, 0), datetime(2026, 12, 15, 0, 10)),
    ],
)
def test_the_slot_is_the_latest_time_the_crontab_matches(run_schedule, now, slot):
    due = entry(run_schedule, last_run_at=now - timedelta(days=400), now=now.replace(tzinfo=UTC))

    assert slot_of(due) == slot.replace(tzinfo=UTC)


def test_a_crontab_in_another_time_zone_matches_in_that_zone_and_its_slot_is_in_utc():
    kolkata = Celery("scheduling-tests-ist", set_as_current=False)
    kolkata.conf.enable_utc = True
    kolkata.conf.timezone = "Asia/Kolkata"
    run_schedule = crontab(hour=0, minute=30)  # 00:30 IST = 19:00 UTC the day before
    run_schedule.app = kolkata
    run_schedule.nowfun = lambda: datetime(2026, 12, 14, 19, 5, tzinfo=UTC)
    due = ScheduleEntry(name="job", task="tests.job", schedule=run_schedule, app=kolkata)

    assert slot_of(due) == datetime(2026, 12, 14, 19, 0, tzinfo=UTC)


def test_a_crontab_that_never_matches_has_no_slot():
    never = crontab(minute=0, hour=0, day_of_month=31, month_of_year=2)  # 31 February
    now = datetime(2026, 12, 15, tzinfo=UTC)

    assert latest_crontab_time(never, now) is None


def test_finding_a_rare_slot_takes_few_steps():
    yearly = crontab(minute=0, hour=0, day_of_month=1, month_of_year=1)
    started = time.perf_counter()

    assert latest_crontab_time(yearly, datetime(2026, 12, 31, 23, 59, tzinfo=UTC)) == datetime(2026, 1, 1, tzinfo=UTC)
    assert time.perf_counter() - started < 0.5


@pytest.mark.parametrize(
    ("run_schedule", "seconds"),
    [
        (crontab(minute="*/15"), 15 * 60),
        (crontab(hour=0, minute=5), 24 * 3600),
        (crontab(hour="0,12", minute=0), 12 * 3600),
        (crontab(minute=0, hour=3, day_of_week=1), 7 * 24 * 3600),
        (schedule(60.0), None),
    ],
)
def test_the_interval_is_the_gap_between_the_last_two_crontab_times(run_schedule, seconds):
    if isinstance(run_schedule, crontab):
        run_schedule.app = app

    assert interval_of(run_schedule, datetime(2026, 12, 15, 9, 7, tzinfo=UTC)) == seconds


def test_an_interval_schedule_has_no_slot():
    assert (
        slot_of(entry(schedule(60.0), datetime(2026, 12, 15, tzinfo=UTC), datetime(2026, 12, 15, 0, 1, tzinfo=UTC)))
        is None
    )


class Recording(SlotScheduler):
    """A SlotScheduler that keeps no file and sends nothing: it records what it would send."""

    def __init__(self, entries):
        # Scheduler.__init__ would open the schedule file; these are the attributes apply_async reads.
        self.app = app
        self.sent = []
        self.data = {e.name: e for e in entries}
        self._tasks_since_sync = 0
        self._last_sync = None

    @property
    def schedule(self):
        return self.data

    def should_sync(self):
        return False

    def send_task(self, name, args, kwargs, producer=None, **options):
        self.sent.append(options)


def test_the_scheduler_stamps_the_slot_and_keeps_it_out_of_the_stored_entry():
    now = datetime(2026, 12, 15, 0, 5, 1, tzinfo=UTC)
    due = entry(crontab(hour=0, minute=5), datetime(2026, 12, 14, 0, 5, 1, tzinfo=UTC), now)
    due.options = {"headers": {"other": "kept"}}
    scheduler = Recording([due])

    scheduler.apply_async(due, advance=False)

    assert scheduler.sent == [{"headers": {"other": "kept", SLOT_HEADER: "2026-12-15T00:05:00+00:00"}}]
    assert due.options == {"headers": {"other": "kept"}}
    assert scheduler.data["job"].options == {"headers": {"other": "kept"}}


def test_the_scheduler_advances_the_entry_once_and_stamps_the_slot_it_was_due_for():
    now = datetime(2026, 12, 15, 0, 5, 1, tzinfo=UTC)
    due = entry(crontab(hour=0, minute=5), datetime(2026, 12, 14, 0, 5, 1, tzinfo=UTC), now)
    scheduler = Recording([due])

    scheduler.apply_async(due)

    assert scheduler.sent[0]["headers"] == {SLOT_HEADER: "2026-12-15T00:05:00+00:00"}
    assert scheduler.data["job"].total_run_count == due.total_run_count + 1
    assert "headers" not in scheduler.data["job"].options


def test_the_scheduler_sends_an_interval_entry_unstamped():
    due = entry(schedule(60.0), datetime(2026, 12, 15, tzinfo=UTC), datetime(2026, 12, 15, 0, 1, tzinfo=UTC))
    scheduler = Recording([due])

    scheduler.apply_async(due, advance=False)

    assert scheduler.sent == [{}]


@scheduled("unit-job")
def job(value):
    return value * 2


def test_the_decorator_names_its_schedule_and_keeps_the_function_name():
    assert job.schedule_name == "unit-job"
    assert job.__name__ == "job"


def test_a_direct_call_runs_the_body_and_claims_nothing(monkeypatch):
    claims = []
    monkeypatch.setattr(scheduling, "_claim", lambda *args: claims.append(args))

    assert job(21) == 42
    assert claims == []


def test_a_direct_call_of_the_task_claims_nothing(monkeypatch):
    claims = []
    monkeypatch.setattr(scheduling, "_claim", lambda *args: claims.append(args))
    task = app.task(name="tests.unit_job")(job)

    assert task(4) == 8
    assert claims == []


@pytest.mark.django_db
def test_a_run_inside_a_transaction_is_refused(monkeypatch):
    claims = []
    monkeypatch.setattr(scheduling, "_claim", lambda *args: claims.append(args))
    task = app.task(name="tests.unit_job_in_transaction")(job)

    with pytest.raises(scheduling.ScheduledRunInTransaction):
        task.apply(args=(1,), task_id="00000000-0000-4000-8000-0000000000aa", throw=True)
    assert claims == []
