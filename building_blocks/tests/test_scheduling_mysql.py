"""Scheduled runs claim schedule_run slots in MySQL (issue 0067).

Claims commit at once, so these tests are transaction=True. Django's flush covers managed tables
only and every table here is unmanaged, so each test deletes its own rows: each uses a schedule
name of its own.
"""

import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from celery import Celery
from celery.schedules import crontab
from django.core.management import call_command
from django.db import connection, connections

from building_blocks.models import ScheduleRun
from building_blocks.scheduling import SLOT_HEADER, heartbeats, scheduled, seconds_since_last_success

UTC = timezone.utc
SLOT = datetime(2026, 12, 15, 0, 5, tzinfo=UTC)

pytestmark = [pytest.mark.mysql, pytest.mark.django_db(transaction=True, available_apps=["building_blocks"])]

app = Celery("scheduling-mysql-tests", set_as_current=False)


@pytest.fixture
def name():
    schedule = f"test-{uuid.uuid4().hex[:12]}"
    yield schedule
    ScheduleRun.objects.filter(schedule=schedule).delete()


def make_task(name, body):
    """A task for the schedule name whose body is body(), registered on a local app."""

    @scheduled(name)
    def run():
        return body()

    run.__name__ = f"run_{name.replace('-', '_')}"
    return app.task(name=f"tests.{run.__name__}")(run)


def run_slot(task, slot=SLOT, task_id=None):
    """One beat message for slot: its own task id unless given, and the slot header."""
    return task.apply(task_id=task_id or str(uuid.uuid4()), headers={SLOT_HEADER: slot.isoformat()}, throw=True).get()


def rows(name):
    return list(ScheduleRun.objects.filter(schedule=name).values_list("slot_start", "status", "claimed_by"))


def test_a_second_message_for_the_same_slot_doesnt_run_the_body(name):
    calls = []
    task = make_task(name, lambda: calls.append(1) or "done")
    first = str(uuid.uuid4())

    assert run_slot(task, task_id=first) == "done"
    assert run_slot(task) is None
    assert calls == [1]
    assert rows(name) == [(SLOT, "succeeded", first)]


def test_two_runs_of_the_same_slot_at_once_run_the_body_once(name):
    calls = []
    started = threading.Barrier(2)

    def body():
        calls.append(1)
        return "done"

    task = make_task(name, body)
    results = []

    def beat():
        started.wait()
        try:
            results.append(run_slot(task))
        finally:
            connections.close_all()

    beats = [threading.Thread(target=beat) for _ in range(2)]
    for thread in beats:
        thread.start()
    for thread in beats:
        thread.join()

    assert sorted(results, key=str) == [None, "done"]  # one ran the body, the other skipped
    assert calls == [1]
    assert [status for _, status, _ in rows(name)] == ["succeeded"]


def test_each_slot_runs(name):
    calls = []
    task = make_task(name, lambda: calls.append(1))

    run_slot(task, SLOT)
    run_slot(task, SLOT + timedelta(minutes=15))

    assert calls == [1, 1]
    assert sorted(slot for slot, _, _ in rows(name)) == [SLOT, SLOT + timedelta(minutes=15)]


def test_a_failure_is_recorded_and_raised(name):
    def body():
        raise ValueError("no")

    task = make_task(name, body)
    task_id = str(uuid.uuid4())

    with pytest.raises(ValueError):
        run_slot(task, task_id=task_id)

    run = ScheduleRun.objects.get(schedule=name, slot_start=SLOT)
    assert (run.status, run.claimed_by) == ("failed", task_id)
    assert run.finished_at is not None


def test_a_retry_of_a_failed_run_takes_its_slot_over(name):
    attempts = []

    def body():
        attempts.append(1)
        if len(attempts) == 1:
            raise ValueError("first attempt")
        return "done"

    task = make_task(name, body)
    task_id = str(uuid.uuid4())
    with pytest.raises(ValueError):
        run_slot(task, task_id=task_id)

    assert run_slot(task, task_id=task_id) == "done"
    assert rows(name) == [(SLOT, "succeeded", task_id)]


def test_another_message_doesnt_take_over_a_failed_slot(name):
    def body():
        raise ValueError("no")

    task = make_task(name, body)
    with pytest.raises(ValueError):
        run_slot(task)

    assert run_slot(task) is None


def test_a_redelivered_message_doesnt_rerun_a_slot_that_succeeded(name):
    calls = []
    task = make_task(name, lambda: calls.append(1))
    task_id = str(uuid.uuid4())

    run_slot(task, task_id=task_id)
    run_slot(task, task_id=task_id)

    assert calls == [1]


def test_a_message_without_the_header_claims_the_minute_it_started(name, caplog):
    task = make_task(name, lambda: "done")
    before = datetime.now(UTC).replace(second=0, microsecond=0)

    assert task.apply(task_id=str(uuid.uuid4()), throw=True).get() == "done"

    ((slot, status, _),) = rows(name)
    assert status == "succeeded"
    assert before <= slot <= datetime.now(UTC)
    assert slot.second == 0 and slot.microsecond == 0
    assert "no mu_slot_start header" in caplog.text


def test_seconds_since_last_success_reads_the_newest_success(name):
    now = datetime(2026, 12, 15, 1, 0, tzinfo=UTC)
    for minutes, status in ((5, "succeeded"), (20, "succeeded"), (35, "failed")):
        ScheduleRun.objects.create(
            schedule=name,
            slot_start=SLOT + timedelta(minutes=minutes),
            claimed_by=str(uuid.uuid4()),
            claimed_at=SLOT + timedelta(minutes=minutes),
            finished_at=SLOT + timedelta(minutes=minutes, seconds=30),
            status=status,
        )

    # The newest success finished at 00:25:30, 34.5 minutes before 01:00.
    assert seconds_since_last_success(name, now=now) == 34.5 * 60


def test_seconds_since_last_success_is_none_before_any_success(name):
    assert seconds_since_last_success(name) is None


def test_the_claim_is_committed_while_the_body_runs(name):
    """Another connection sees the running claim, so a second beat can't claim it meanwhile."""
    seen = []

    def body():
        def look():
            try:
                seen.extend(ScheduleRun.objects.filter(schedule=name).values_list("status", flat=True))
            finally:
                connection.close()

        other = threading.Thread(target=look)
        other.start()
        other.join()

    run_slot(make_task(name, body))

    assert seen == ["running"]


def succeeded_at(name, finished_at):
    ScheduleRun.objects.create(
        schedule=name,
        slot_start=floor_minute_of(finished_at),
        claimed_by=str(uuid.uuid4()),
        claimed_at=finished_at,
        finished_at=finished_at,
        status="succeeded",
    )


def floor_minute_of(moment):
    return moment.replace(second=0, microsecond=0)


@pytest.fixture
def other_name():
    schedule = f"test-{uuid.uuid4().hex[:12]}"
    yield schedule
    ScheduleRun.objects.filter(schedule=schedule).delete()


def test_a_schedule_is_late_after_two_intervals_without_a_success(name, other_name):
    now = datetime(2026, 12, 15, 1, 0, tzinfo=UTC)
    succeeded_at(name, now - timedelta(minutes=29))  # every 15 minutes: two missed would be 30
    succeeded_at(other_name, now - timedelta(minutes=31))
    every_quarter = {"schedule": crontab(minute="*/15")}

    found = {beat["schedule"]: beat for beat in heartbeats({name: every_quarter, other_name: every_quarter}, now=now)}

    assert found[name] == {"schedule": name, "seconds_since_success": 29 * 60, "interval_seconds": 900, "late": False}
    assert (found[other_name]["seconds_since_success"], found[other_name]["late"]) == (31 * 60, True)


def test_a_schedule_with_no_success_yet_isnt_late(name):
    (beat,) = heartbeats({name: {"schedule": crontab(minute="*/15")}})

    assert (beat["seconds_since_success"], beat["late"]) == (None, False)


def test_the_command_reports_each_schedule_and_exits_1_when_one_is_late(name, other_name, settings, capsys):
    now = datetime.now(UTC)
    succeeded_at(name, now - timedelta(minutes=1))
    succeeded_at(other_name, now - timedelta(hours=1))
    settings.CELERY_BEAT_SCHEDULE = {
        name: {"schedule": crontab(minute="*/15")},
        other_name: {"schedule": crontab(minute="*/15")},
    }

    with pytest.raises(SystemExit) as exited:
        call_command("schedule_heartbeats")

    output = capsys.readouterr()
    assert exited.value.code == 1
    assert f"{name}: last success 60 s ago, every 900 s\n" in output.out
    assert f"{other_name}: last success 3600 s ago, every 900 s, LATE" in output.out
    assert f"1 schedule(s) late: {other_name}." in output.err
