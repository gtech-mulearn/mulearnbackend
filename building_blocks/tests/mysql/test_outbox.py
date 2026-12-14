"""The outbox writes one row per event, in the caller's transaction (issues 0059 and 0060).

The messaging tables exist only on the MySQL tier, loaded from schema/latest.sql.
"""

import zlib
from dataclasses import dataclass

import pytest
from django.db import IntegrityError, connection, transaction

from building_blocks import clock
from building_blocks.messaging import outbox
from building_blocks.messaging.events import IntegrationEvent, rfc3339
from building_blocks.messaging.models import InboxRecord, OutboxEvent
from building_blocks.messaging.outbox import NotInTransaction

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]


@dataclass(frozen=True)
class Probed(IntegrationEvent):
    EVENT_TYPE = "outbox_probe.probed"
    VERSION = 1
    PRODUCER = "outbox_probe"

    count: int


def probe(count=1):
    return Probed(aggregate_type="probe", aggregate_id=f"p-{count}", count=count)


def rows(event):
    return OutboxEvent.objects.filter(event_id=event.event_id)


def test_a_rollback_leaves_no_row():
    event = probe()

    with pytest.raises(RuntimeError, match="undo"), transaction.atomic():
        outbox.publish(event)
        raise RuntimeError("undo")

    assert not rows(event).exists()


def test_a_commit_leaves_one_row_named_by_the_short_type():
    event = probe()

    with transaction.atomic():
        outbox.publish(event, causation_id="01936b2e-5b7e-7c2a-9d1e-3f4a5b6c7d8e")

    row = rows(event).get()
    assert (row.type, row.source, row.subject) == ("outbox_probe.probed", "/mulearn/outbox_probe", "probe:p-1")
    assert row.envelope == event.to_envelope(causation_id="01936b2e-5b7e-7c2a-9d1e-3f4a5b6c7d8e")
    assert row.envelope["type"] == "org.mulearn.outbox_probe.probed.v1"
    assert rfc3339(row.occurred_at) == row.envelope["time"]
    assert (row.published_at, row.claimed_until, row.attempts) == (None, None, 0)


def test_the_database_computes_the_relay_partition():
    event = probe(7)

    with transaction.atomic():
        outbox.publish(event)

    with connection.cursor() as cursor:
        cursor.execute("SELECT relay_partition FROM outbox_event WHERE event_id = %s", [event.event_id])
        assert cursor.fetchone()[0] == zlib.crc32(b"probe:p-7") % 16


def test_one_event_is_published_once():
    event = probe()

    with pytest.raises(IntegrityError), transaction.atomic():
        outbox.publish(event)
        outbox.publish(event)

    assert not rows(event).exists()


@pytest.mark.django_db(transaction=True, available_apps=["building_blocks"])
def test_publishing_outside_a_transaction_raises_and_writes_nothing():
    event = probe()

    with pytest.raises(NotInTransaction):
        outbox.publish(event)

    assert not rows(event).exists()


def test_a_partial_key_row_is_deleted_by_its_whole_key():
    now = clock.now()
    InboxRecord.objects.create(
        consumer="probe.consumer", event_id="00000000-0000-7000-8000-000000000001", processed_at=now
    )
    InboxRecord.objects.create(
        consumer="probe.consumer", event_id="00000000-0000-7000-8000-000000000002", processed_at=now
    )

    InboxRecord.objects.filter(consumer="probe.consumer", event_id="00000000-0000-7000-8000-000000000001").delete()

    assert list(InboxRecord.objects.filter(consumer="probe.consumer").values_list("event_id", flat=True)) == [
        "00000000-0000-7000-8000-000000000002"
    ]
