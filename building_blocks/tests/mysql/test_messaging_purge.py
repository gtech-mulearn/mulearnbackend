"""Purging the messaging tables on MySQL (issue 0063): what purge deletes, and what it never does.

purge() refuses to run inside a transaction, since each batch must commit on its own, so these
tests are transaction=True. outbox_event and inbox_record are unmanaged, so Django's flush skips
them: each test removes its own purge_probe rows. The tests purge as of NOW, in 2020: every row
another test could leave behind is younger than NOW's cutoff, so the purge never touches it.
"""

import uuid
from datetime import datetime, timedelta, timezone
from io import StringIO

import pytest
from django.core.management import call_command
from django.db import connection, transaction

from building_blocks import clock
from building_blocks.messaging import retention
from building_blocks.messaging.models import InboxRecord, OutboxEvent
from building_blocks.messaging.retention import RETENTION, PurgeInTransaction, purge

pytestmark = [pytest.mark.mysql, pytest.mark.django_db(transaction=True, available_apps=["building_blocks"])]

NOW = datetime(2020, 6, 1, 12, 0, tzinfo=timezone.utc)
CUTOFF = NOW - RETENTION
JUST = timedelta(microseconds=1)  # DATETIME(6) keeps it


def tables():
    OutboxEvent.objects.filter(source="purge_probe").delete()
    InboxRecord.objects.filter(consumer__startswith="purge_probe.").delete()


@pytest.fixture(autouse=True)
def fresh():
    tables()
    yield
    tables()


def outbox_row(*, published_at, occurred_at=None, claimed_until=None):
    return OutboxEvent.objects.create(
        event_id=str(uuid.uuid4()),
        type="org.mulearn.purge_probe.happened.v1",
        source="purge_probe",
        subject="probe",
        envelope={},
        occurred_at=occurred_at or published_at,
        claimed_until=claimed_until,
        published_at=published_at,
    ).id


def inbox_row(consumer, *, processed_at):
    event_id = str(uuid.uuid4())
    InboxRecord.objects.create(consumer=consumer, event_id=event_id, processed_at=processed_at)
    return (consumer, event_id)


def outbox_left():
    return set(OutboxEvent.objects.filter(source="purge_probe").values_list("id", flat=True))


def inbox_left():
    return set(InboxRecord.objects.filter(consumer__startswith="purge_probe.").values_list("consumer", "event_id"))


def no_pause(seconds):
    pass


# ── what is deleted ─────────────────────────────────────────────────────────


def test_the_purge_never_deletes_an_unpublished_outbox_row_or_one_published_within_30_days():
    unpublished = outbox_row(published_at=None, occurred_at=NOW - timedelta(days=400))
    claimed = outbox_row(
        published_at=None, occurred_at=NOW - timedelta(days=400), claimed_until=NOW - timedelta(days=399)
    )
    old = outbox_row(published_at=CUTOFF - JUST)
    at_cutoff = outbox_row(published_at=CUTOFF)
    young = outbox_row(published_at=CUTOFF + JUST, occurred_at=NOW - timedelta(days=400))

    result = purge(now=NOW, sleep=no_pause)

    assert outbox_left() == {unpublished, claimed, at_cutoff, young}
    assert old not in outbox_left()
    assert result.deleted["outbox_event"] == 1


def test_the_purge_never_deletes_an_inbox_row_younger_than_30_days_even_of_the_same_consumer():
    # inbox_record's key is (consumer, event_id), but Django sees only consumer: a delete matched
    # on that would take the young rows of every consumer with an old one.
    old = inbox_row("purge_probe.one", processed_at=CUTOFF - JUST)
    at_cutoff = inbox_row("purge_probe.one", processed_at=CUTOFF)
    young = inbox_row("purge_probe.one", processed_at=NOW)
    other_old = inbox_row("purge_probe.two", processed_at=CUTOFF - timedelta(days=1))

    result = purge(now=NOW, sleep=no_pause)

    assert inbox_left() == {at_cutoff, young}
    assert old not in inbox_left() and other_old not in inbox_left()
    assert result.deleted["inbox_record"] == 2


# ── how it deletes ──────────────────────────────────────────────────────────


def test_the_purge_deletes_in_batches_with_a_pause_between_them():
    for day in range(5):
        outbox_row(published_at=CUTOFF - timedelta(days=day + 1))
    for day in range(3):
        inbox_row("purge_probe.one", processed_at=CUTOFF - timedelta(days=day + 1))
    pauses = []

    result = purge(now=NOW, batch=2, pause_seconds=0.25, sleep=pauses.append)

    assert result.deleted == {"outbox_event": 5, "inbox_record": 3}
    assert result.finished
    # outbox_event in batches of 2, 2 and 1; inbox_record 2 and 1: a pause after each full batch.
    assert pauses == [0.25, 0.25, 0.25]
    assert outbox_left() == set() and inbox_left() == set()


def test_a_purge_that_has_used_its_budget_starts_no_other_batch():
    for day in range(5):
        outbox_row(published_at=CUTOFF - timedelta(days=day + 1))
    inbox = inbox_row("purge_probe.one", processed_at=CUTOFF - JUST)

    result = purge(now=NOW, batch=2, budget_seconds=0, sleep=no_pause)

    assert result.deleted == {"outbox_event": 2}
    assert not result.finished
    assert len(outbox_left()) == 3 and inbox_left() == {inbox}


def test_a_dry_run_counts_and_deletes_nothing():
    outbox_row(published_at=CUTOFF - JUST)
    outbox_row(published_at=None, occurred_at=CUTOFF - JUST)
    inbox_row("purge_probe.one", processed_at=CUTOFF - JUST)

    result = purge(now=NOW, dry_run=True)

    assert result.deleted == {"outbox_event": 1, "inbox_record": 1}
    assert len(outbox_left()) == 2 and len(inbox_left()) == 1


def test_a_purge_inside_a_transaction_is_refused():
    old = outbox_row(published_at=CUTOFF - JUST)

    with transaction.atomic():
        with pytest.raises(PurgeInTransaction):
            purge(now=NOW)

    assert outbox_left() == {old}


def test_each_batch_walks_its_index_never_the_table():
    # The optimizer picks a range or an ordered walk of the whole index from its row estimates, which
    # vary on a near-empty test table. Either reads the index in order and stops at the LIMIT; a table
    # scan ("ALL") or another index would not.
    expected = {"outbox_event": "idx_outbox_event_pending", "inbox_record": "idx_inbox_record_processed_at"}
    cutoff = connection.ops.adapt_datetimefield_value(CUTOFF)
    with connection.cursor() as cursor:
        for table, (where, order) in retention.PURGED.items():
            cursor.execute(f"EXPLAIN DELETE FROM {table} WHERE {where} ORDER BY {order} LIMIT 5000", [cutoff])
            columns = [column[0] for column in cursor.description]
            plan = dict(zip(columns, cursor.fetchone(), strict=True))
            assert (plan["key"], plan["type"] in {"range", "index"}) == (expected[table], True), (table, plan)
            assert "filesort" not in (plan["Extra"] or ""), (table, plan)


# ── the command and the daily task ──────────────────────────────────────────


def test_the_command_deletes_what_is_older_than_30_days_and_says_so():
    now = clock.now()
    old = outbox_row(published_at=now - RETENTION - timedelta(minutes=1))
    young = outbox_row(published_at=now - RETENTION + timedelta(minutes=1))
    inbox_row("purge_probe.one", processed_at=now - RETENTION - timedelta(minutes=1))
    out = StringIO()

    call_command("purge_messaging", stdout=out)

    assert outbox_left() == {young} and old not in outbox_left()
    assert inbox_left() == set()
    lines = out.getvalue().splitlines()
    assert [line.split(" older than ")[0] for line in lines] == [
        "Deleted 1 outbox_event rows",
        "Deleted 1 inbox_record rows",
    ]


def test_the_command_with_dry_run_deletes_nothing():
    outbox_row(published_at=clock.now() - RETENTION - timedelta(minutes=1))
    out = StringIO()

    call_command("purge_messaging", "--dry-run", stdout=out)

    assert len(outbox_left()) == 1
    assert out.getvalue().startswith("Would delete 1 outbox_event rows older than ")


def test_the_daily_task_purges_within_its_time_budget(monkeypatch):
    calls = []
    real_purge = retention.purge

    def purge_spy(**options):
        calls.append(options)
        return real_purge(**options)

    monkeypatch.setattr(retention, "purge", purge_spy)
    old = outbox_row(published_at=clock.now() - RETENTION - timedelta(minutes=1))

    # Called outside a Celery run, a scheduled task claims no slot and runs its body.
    assert retention.purge_daily() == {"outbox_event": 1, "inbox_record": 0}

    assert calls == [{"budget_seconds": retention.TASK_BUDGET_SECONDS}]
    assert old not in outbox_left()
